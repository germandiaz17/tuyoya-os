import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app import worker
from app.config import Settings, get_settings
from app.main import app
from app.models import Message, Order, OrderStatus
from app.services.conversations import format_cop, intent, product_summary
from app.services.schedule import is_quiet, next_send_time
from app.services.templates import CONFIRMATION, get_template
from app.services.whatsapp import (
    WhatsAppClient,
    WhatsAppError,
    parse_webhook,
    verify_signature,
)

SECRET = "wa-secret"
PHONE = "+573001112233"


def wa_settings(**kw) -> Settings:
    base = dict(
        whatsapp_token="tok",
        whatsapp_phone_number_id="123",
        whatsapp_app_secret=SECRET,
        whatsapp_verify_token="verify-me",
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _settings_override():
    app.dependency_overrides[get_settings] = lambda: wa_settings()
    yield
    app.dependency_overrides.pop(get_settings, None)


def sign(body: bytes) -> dict[str, str]:
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}", "Content-Type": "application/json"}


def inbound_payload(wamid: str, text: str, kind: str = "text") -> dict:
    message = {"from": "573001112233", "id": wamid, "type": kind}
    if kind == "text":
        message["text"] = {"body": text}
    else:
        message["button"] = {"text": text, "payload": text}
    return {"entry": [{"changes": [{"field": "messages", "value": {"messages": [message]}}]}]}


async def make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION, **kw) -> int:
    async with session_factory() as s:
        order = Order(
            shopify_id=kw.pop("shopify_id", 1),
            shopify_name="#1",
            status=status,
            customer_name="Ana Pérez",
            phone=kw.pop("phone", PHONE),
            department="Antioquia",
            city="Medellín",
            address1="Calle 10 # 20-30",
            address2="Barrio Laureles, apto 301",
            quantity=2,
            total=Decimal("89900"),
            raw={"line_items": [{"quantity": 2, "title": "Crema Candela 300 ml"}]},
            events=[],
        )
        s.add(order)
        await s.commit()
        return order.id


# ---- pure helpers -------------------------------------------------------------------------


def test_signature():
    body = b"{}"
    header = sign(body)["X-Hub-Signature-256"]
    assert verify_signature(body, header, SECRET)
    assert not verify_signature(body, "sha256=bad", SECRET)
    assert not verify_signature(body, None, SECRET)
    assert not verify_signature(body, header, "")


def test_intent_and_format():
    assert intent("Sí, confirmo") == "confirm"
    assert intent("SI") == "confirm"
    assert intent("Cancelar pedido") == "cancel"
    assert intent("¿cuándo llega?") is None
    assert format_cop(Decimal("89900.00")) == "$89.900"


def test_intent_reads_everyday_confirmations():
    """#1146: "Así es mi pedido tal cual" stayed unconfirmed while the assistant was down."""
    for text in ("Así es mi pedido tal cual", "Tal cual", "Correcto", "Está bien",
                 "De acuerdo", "Perfecto", "Exacto", "ok sí lo necesito"):
        assert intent(text) == "confirm", text
    for text in ("Tal vez mañana", "Correcto pero cambien la dirección", "Ok", "Listo",
                 "Está bien, ¿cuándo llega?", "Perfecto, cuánto cuesta el envío", "No"):
        assert intent(text) is None, text


def test_quiet_hours_bogota():
    def utc(h):  # Bogotá is UTC-5
        return datetime(2026, 10, 26, h, 0, tzinfo=UTC)

    assert is_quiet(utc(11), "America/Bogota", 7, 21) is True  # 06:00 local
    assert is_quiet(utc(15), "America/Bogota", 7, 21) is False  # 10:00 local
    assert is_quiet(utc(2), "America/Bogota", 7, 21) is True  # 21:00 local (previous day)
    assert next_send_time(utc(11), "America/Bogota", 7, 21) == utc(12)  # 07:00 local
    assert next_send_time(utc(3), "America/Bogota", 7, 21) == datetime(
        2026, 10, 26, 12, tzinfo=UTC
    )
    assert next_send_time(utc(15), "America/Bogota", 7, 21) == utc(15)


def test_parse_webhook_button_and_status():
    payload = inbound_payload("wamid.1", "Sí, confirmo", kind="button")
    payload["entry"][0]["changes"][0]["value"]["statuses"] = [
        {"id": "wamid.9", "status": "failed", "errors": [{"title": "Undeliverable"}]}
    ]
    messages, statuses = parse_webhook(payload)
    first = messages[0]
    assert (first.phone, first.text, first.kind) == (PHONE, "Sí, confirmo", "button")
    assert (statuses[0].status, statuses[0].error) == ("failed", "Undeliverable")


# ---- client -------------------------------------------------------------------------------


async def test_send_template_payload():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})

    wa = WhatsAppClient(wa_settings(), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    wamid = await wa.send_template(PHONE, "confirmacion_pedido", "es", ["Ana", "2 x Crema"])
    assert wamid == "wamid.OUT"
    body = json.loads(seen[0].content)
    assert body["to"] == "573001112233"
    assert body["template"]["name"] == "confirmacion_pedido"
    assert body["template"]["components"][0]["parameters"][1]["text"] == "2 x Crema"
    assert seen[0].headers["Authorization"] == "Bearer tok"
    assert "/v24.0/123/messages" in str(seen[0].url)


async def test_send_error_surfaces():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "template not found"}})

    wa = WhatsAppClient(wa_settings(), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(WhatsAppError, match="template not found"):
        await wa.send_template(PHONE, "x", "es", [])


# ---- webhook endpoint -----------------------------------------------------------------------


async def test_verification_handshake(client):
    ok = await client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"},
    )
    assert (ok.status_code, ok.text) == (200, "42")
    bad = await client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"},
    )
    assert bad.status_code == 403


async def test_rejects_bad_signature(client):
    body = json.dumps(inbound_payload("w1", "si")).encode()
    response = await client.post(
        "/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}
    )
    assert response.status_code == 401


async def test_button_reply_confirms_order_and_is_idempotent(client, session_factory):
    order_id = await make_order(session_factory)
    body = json.dumps(inbound_payload("wamid.A", "Sí, confirmo", kind="button")).encode()
    for _ in range(2):  # Meta retries deliveries
        response = await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
        assert response.status_code == 200
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.CONFIRMED
        messages = (await s.execute(select(Message))).scalars().all()
        assert len(messages) == 1 and messages[0].order_id == order_id


async def test_cancel_and_free_text(client, session_factory):
    order_id = await make_order(session_factory)
    text = json.dumps(inbound_payload("wamid.B", "¿Cuándo llega?")).encode()
    await client.post("/webhooks/whatsapp", content=text, headers=sign(text))
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.AWAITING_CONFIRMATION
    cancel = json.dumps(inbound_payload("wamid.C", "Cancelar pedido", kind="button")).encode()
    await client.post("/webhooks/whatsapp", content=cancel, headers=sign(cancel))
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.CANCELLED


async def test_message_without_order_is_stored(client, session_factory):
    body = json.dumps(inbound_payload("wamid.D", "hola")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    async with session_factory() as s:
        message = (await s.execute(select(Message))).scalar_one()
        assert message.order_id is None


async def test_status_updates_only_move_forward(client, session_factory):
    order_id = await make_order(session_factory)
    async with session_factory() as s:
        s.add(
            Message(order_id=order_id, phone=PHONE, direction="outbound", external_id="wamid.O",
                    status="sent")
        )
        await s.commit()

    async def send_status(status):
        statuses = [{"id": "wamid.O", "status": status}]
        payload = {"entry": [{"changes": [{"value": {"statuses": statuses}}]}]}
        body = json.dumps(payload).encode()
        await client.post("/webhooks/whatsapp", content=body, headers=sign(body))

    await send_status("read")
    await send_status("delivered")  # late, must not downgrade
    async with session_factory() as s:
        assert (await s.execute(select(Message))).scalar_one().status == "read"


# ---- worker job -----------------------------------------------------------------------------


class FakeWhatsApp:
    configured = True

    def __init__(self):
        self.sent = []

    async def send_template(self, to, name, language, params):
        self.sent.append((to, name, language, params))
        return "wamid.SENT"


class FakeRedis:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, *args, **kw):
        self.jobs.append((name, args, kw))


def at(hour_utc: int):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 26, hour_utc, 0, tzinfo=UTC)

    return FakeDatetime


async def test_send_confirmation_sends_and_marks_awaiting(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "datetime", at(15))
    fake = FakeWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)

    assert await worker.send_confirmation({}, order_id) == "sent"
    to, name, language, params = fake.sent[0]
    assert (to, name, language) == (PHONE, "confirmacion_pedido", "es")
    assert params == ["Ana", "2 x Crema Candela 300 ml", "$89.900",
                      "Calle 10 # 20-30, Barrio Laureles, apto 301", "Medellín, Antioquia"]
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.AWAITING_CONFIRMATION
        assert (await s.execute(select(Message))).scalar_one().external_id == "wamid.SENT"
    assert await worker.send_confirmation({}, order_id) == "skipped"  # never sent twice


async def test_send_confirmation_defers_during_quiet_hours(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    quiet = dict(quiet_before_hour=7, quiet_after_hour=21)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings(**quiet))
    monkeypatch.setattr(worker, "datetime", at(11))  # 06:00 Bogotá
    fake = FakeWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    redis = FakeRedis()

    assert await worker.send_confirmation({"redis": redis}, order_id) == "deferred"
    assert fake.sent == []
    name, args, kw = redis.jobs[0]
    assert (name, args) == ("send_confirmation", (order_id,))
    assert kw["_defer_until"] == datetime(2026, 10, 26, 12, tzinfo=UTC)


async def test_send_confirmation_without_credentials(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "datetime", at(15))

    class Off(FakeWhatsApp):
        configured = False

    monkeypatch.setattr(worker, "get_whatsapp", lambda: Off())
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    assert await worker.send_confirmation({}, order_id) == "not_configured"
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.VALIDATED


def test_confirmation_params_first_name():
    order = Order(customer_name="Martha Ruiz", address1="Cra 1 # 2-3", address2="", city="Bello",
                  department="Antioquia", quantity=3, total=Decimal("119900"), raw={})
    params = get_template("confirmacion_pedido", CONFIRMATION).params(order)
    assert params[0] == "Martha"
    assert params[1] == "3 x Producto"  # no product name is ever hard-coded


def test_product_summary_uses_short_titles():
    order = Order(customer_name="Ana", quantity=3, raw={"line_items": [
        {"quantity": 2, "title": "Creatina en gomitas – Energía para tu día"},
        {"quantity": 1, "title": "Magnesio 7 | 60 masticables"},
    ]})
    assert product_summary(order) == "2 x Creatina en gomitas + 1 x Magnesio 7"


def test_product_summary_names_size_and_color():
    """The customer confirms exactly what ships: #1146 asked "Confirme talla y color"."""
    order = Order(customer_name="Julián", quantity=1, raw={"line_items": [
        {"quantity": 1, "title": "Polo Piqué Clásico Hombre – Regalo de Navidad",
         "variant_title": "M / Verde Militar"},
        {"quantity": 2, "title": "Crema Candela 300 ml", "variant_title": "Default Title"},
    ]})
    assert product_summary(order) == (
        "1 x Polo Piqué Clásico Hombre (M / Verde Militar) + 2 x Crema Candela 300 ml"
    )


async def test_cli_send_test(monkeypatch, capsys):
    from app import cli

    class Fake(FakeWhatsApp):
        pass

    fake = Fake()
    monkeypatch.setattr(cli, "get_whatsapp", lambda: fake)
    monkeypatch.setattr(cli, "get_settings", lambda: wa_settings())
    assert await cli.send_test(PHONE) == 0
    assert fake.sent[0][0] == PHONE and fake.sent[0][1] == "confirmacion_pedido"
    assert "Enviado" in capsys.readouterr().out


def test_missing_phone_in_webhook_is_empty():
    payload = {"entry": [{"changes": [{"value": {"messages": [
        {"id": "w", "type": "text", "text": {"body": "hola"}, "from_user_id": "US.1"}
    ]}}]}]}
    messages, _ = parse_webhook(payload)
    assert messages[0].phone == ""


# ---- missing data ----------------------------------------------------------------------------


async def make_needs_info(session_factory, **kw) -> int:
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO, **kw)
    async with session_factory() as s:
        from app.models import OrderEvent

        s.add(OrderEvent(order_id=order_id, type="missing_data", source="system",
                         data={"fields": ["apellido", "dirección completa"]}))
        await s.commit()
    return order_id


async def test_send_missing_info_asks_once(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "datetime", at(15))
    fake = FakeWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    order_id = await make_needs_info(session_factory)

    assert await worker.send_missing_info({}, order_id) == "sent"
    to, name, _, params = fake.sent[0]
    assert (to, name) == (PHONE, "datos_faltantes")
    assert params == ["Ana", "apellido y dirección completa"]
    assert await worker.send_missing_info({}, order_id) == "skipped"  # same ask is never repeated
    async with session_factory() as s:
        msg = (await s.execute(select(Message))).scalar_one()
        assert msg.body.startswith(
            "Hola Ana, para despachar tu pedido nos faltan estos datos: apellido"
        )
        assert (await s.get(Order, order_id)).status == OrderStatus.NEEDS_INFO


async def test_send_missing_info_without_phone_becomes_exception(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "datetime", at(15))
    monkeypatch.setattr(worker, "get_whatsapp", lambda: FakeWhatsApp())
    order_id = await make_needs_info(session_factory, phone=None)
    assert await worker.send_missing_info({}, order_id) == "no_phone"
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.EXCEPTION


async def test_send_missing_info_defers_in_quiet_hours(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    quiet = dict(quiet_before_hour=7, quiet_after_hour=21)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings(**quiet))
    monkeypatch.setattr(worker, "datetime", at(11))
    fake = FakeWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    order_id = await make_needs_info(session_factory)
    redis = FakeRedis()
    assert await worker.send_missing_info({"redis": redis}, order_id) == "deferred"
    assert fake.sent == [] and redis.jobs[0][0] == "send_missing_info"


async def test_patch_fixes_data_and_revalidates(client, session_factory, queue, auth):
    order_id = await make_needs_info(session_factory)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.customer_name = "Ana"
        order.address1 = "Calle 1"
        await s.commit()

    r = await client.patch(
        f"/api/orders/{order_id}",
        json={"customer_name": "Ana Pérez", "address1": "Calle 10 # 20-30",
              "phone": "300 111 2233"},
        headers=auth,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "validated"
    assert body["phone"] == "+573001112233"
    types = [e["type"] for e in body["events"]]
    assert "edited" in types
    assert queue.jobs[-1][0] == "send_confirmation"


async def test_patch_still_missing_asks_again_and_bad_phone_rejected(
    client, session_factory, queue, auth
):
    order_id = await make_needs_info(session_factory)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.customer_name = "Ana"
        order.address1 = "Calle 1"
        await s.commit()
    r = await client.patch(f"/api/orders/{order_id}", json={"city": "Bello"}, headers=auth)
    assert r.json()["status"] == "needs_info"
    assert queue.jobs[-1][0] == "send_missing_info"
    bad = await client.patch(f"/api/orders/{order_id}", json={"phone": "123"}, headers=auth)
    assert bad.status_code == 422


async def test_revalidate_job_moves_to_validated(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    order_id = await make_needs_info(session_factory)
    redis = FakeRedis()
    assert await worker.revalidate_order({"redis": redis}, order_id, "w1") == "validated"
    assert redis.jobs[0][0] == "send_confirmation"


def test_no_quiet_hours_by_default():
    def utc(h):
        return datetime(2026, 10, 26, h, 0, tzinfo=UTC)

    s = Settings()
    assert not is_quiet(utc(2), "America/Bogota", s.quiet_before_hour, s.quiet_after_hour)
    assert not is_quiet(utc(8), "America/Bogota", s.quiet_before_hour, s.quiet_after_hour)


async def test_template_params_have_no_line_breaks():
    """Meta rejects a parameter with a new line (error 132018): an address is flattened."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})

    wa = WhatsAppClient(wa_settings(), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await wa.send_template(PHONE, "confirmacion_pedido", "es",
                           ["Ana", "frente al colegio\nConfite", "a\t\tb     c", ""])
    body = json.loads(seen[0].content)
    params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    assert params == ["Ana", "frente al colegio Confite", "a b c", "-"]
