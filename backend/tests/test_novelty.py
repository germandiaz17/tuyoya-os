from datetime import UTC, datetime, timedelta

import pytest

from app.models import Order, OrderEvent, OrderStatus
from app.services.novelty import classify_reply, novelty_action
from tests.test_agent_orders import mcp_db  # noqa: F401  (fixture)
from tests.test_board import call
from tests.test_sweep import NOW, FakeDropi, shipped, sweep
from tests.test_whatsapp import make_order

CASES = [
    ("Si", "yes"), ("sí", "yes"), ("Ok", "yes"), ("dale", "yes"), ("listo", "yes"),
    ("Claro que si", "yes"), ("si señor puede venir", "yes"), ("Ok si lo necesito", "yes"),
    ("Si por favor", "yes"), ("de una", "yes"), ("estoy en casa, pueden venir", "yes"),
    ("no lo quiero", "no"), ("Cancela el pedido", "no"), ("ya no", "no"),
    ("ya no lo necesito", "no"), ("devuelvan eso", "no"), ("No lo necesito, gracias", "no"),
    ("quiero recogerlo en la oficina", "office"), ("lo recojo en la sucursal", "office"),
    ("Pueden dejarlo en la bodega? ", "other"), ("mejor lo recojo mañana en la oficina", "office"),
    ("dejenlo en la oficina de Interrapidisimo", "office"),
    ("a las 3 de la tarde estoy", "schedule"), ("mañana en la tarde", "schedule"),
    ("el lunes puede ser", "schedule"), ("pasen hoy después de las 5", "schedule"),
    ("mañana", "schedule"), ("estoy desde las 6 pm", "schedule"),
    ("cuando llega?", "other"), ("¿por qué no llegó?", "other"), ("no estoy seguro", "other"),
    ("no estaba en casa", "other"), ("Jajaja", "other"), ("", "other"),
]


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_classify_reply(text, expected):
    assert classify_reply(text) == expected


def make(status=OrderStatus.INCIDENT, events=(), carrier="Interrapidisimo"):
    order = Order(
        shopify_id=1, shopify_name="#1", status=status, customer_name="Ana", phone="+573001234567",
        city="Nemocón", carrier=carrier, events=[],
    )
    for type_, data, at in events:
        order.events.append(OrderEvent(type=type_, source="x", data=data, created_at=at))
    return order


T0 = datetime(2026, 10, 27, 8, 0, tzinfo=UTC)


def notice(at=T0, template="novedad_entrega"):
    return ("notice_sent", {"template": template}, at)


def reply(text, at=T0 + timedelta(hours=1)):
    return ("customer_reply", {"text": text}, at)


def test_only_for_incidents():
    assert novelty_action(make(status=OrderStatus.IN_TRANSIT), T0) is None


def test_no_notice_yet_is_review():
    result = novelty_action(make(), T0)
    assert result["action"] == "revisar" and result["hint"] == "Aún no se avisó al cliente"
    assert result["notified_at"] is None and result["hours_waiting"] is None


def test_waiting_then_stale():
    order = make(events=[notice()])
    soon = novelty_action(order, T0 + timedelta(hours=3))
    assert soon["action"] == "esperar" and soon["hours_waiting"] == 3
    assert "reenviar" not in soon["hint"]
    late = novelty_action(order, T0 + timedelta(hours=30))
    assert late["hours_waiting"] == 30 and "sin respuesta, reenviar o llamar" in late["hint"]


def test_address_template_also_counts():
    result = novelty_action(make(events=[notice(template="direccion_no_encontrada")]), T0)
    assert result["action"] == "esperar"


@pytest.mark.parametrize(
    ("text", "action"),
    [("si", "reofrecer"), ("a las 3 estoy", "reofrecer"), ("no lo quiero", "devolver"),
     ("cuando llega?", "revisar")],
)
def test_reply_decides_action(text, action):
    result = novelty_action(make(events=[notice(), reply(text)]), T0 + timedelta(hours=2))
    assert result["action"] == action and result["customer_said"] == text
    assert result["cas_text"] is None


def test_office_builds_cas_text():
    result = novelty_action(make(events=[notice(), reply("lo recojo en la oficina")]), T0)
    assert result["action"] == "caso_cas"
    text = result["cas_text"]
    assert len(text) <= 200
    assert text.startswith("Cliente confirma que recoge en oficina Interrapidisimo Nemocón.")
    assert "Tel +573001234567" in text


def test_reply_before_notice_is_ignored():
    order = make(events=[reply("si", T0 - timedelta(hours=1)), notice()])
    assert novelty_action(order, T0 + timedelta(hours=1))["action"] == "esperar"


def test_naive_datetimes_ok():
    order = make(events=[notice(T0.replace(tzinfo=None))])
    assert novelty_action(order, T0 + timedelta(hours=2))["hours_waiting"] == 2


# ---- exposure ------------------------------------------------------------------------------


async def add_events(session_factory, order_id, events):
    async with session_factory() as s:
        order = await s.get(Order, order_id, options=[])
        for type_, data, at in events:
            s.add(OrderEvent(order_id=order.id, type=type_, source="x", data=data, created_at=at))
        await s.commit()


async def test_api_exposes_novelty_action(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.INCIDENT)
    await add_events(session_factory, order_id, [notice(), reply("dale")])
    one = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert one["novelty_action"]["action"] == "reofrecer"
    listed = (await client.get("/api/orders", headers=auth)).json()
    assert listed[0]["novelty_action"]["customer_said"] == "dale"
    attention = (await client.get("/api/orders/summary", headers=auth)).json()["attention"]
    assert attention[0]["novelty_action"]["action"] == "reofrecer"


async def test_api_novelty_action_none_for_other_status(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.IN_TRANSIT)
    one = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert one["novelty_action"] is None


async def test_agent_lists_novelties(mcp_db, session_factory):  # noqa: F811
    order_id = await make_order(session_factory, status=OrderStatus.INCIDENT)
    await make_order(session_factory, status=OrderStatus.IN_TRANSIT, shopify_id=2)
    await add_events(session_factory, order_id, [notice(), reply("no lo quiero")])
    rows = await call("listar_novedades", agente="Agente de excepciones")
    assert len(rows) == 1
    assert rows[0]["novelty_action"]["action"] == "devolver"
    assert rows[0]["telefono"] and "guia" in rows[0] and "dropi_estado" in rows[0]


async def test_sweep_reports_unanswered(session_factory):
    from app.services.dropi import DropiOrder

    old = NOW - timedelta(hours=30)
    stale = await shipped(session_factory, "D1", OrderStatus.INCIDENT, shopify_id=1)
    fresh = await shipped(session_factory, "D2", OrderStatus.INCIDENT, shopify_id=2)
    await add_events(session_factory, stale, [notice(old)])
    await add_events(session_factory, fresh, [notice(NOW - timedelta(hours=2))])
    dropi = FakeDropi([
        DropiOrder(dropi_id="D1", status="CON NOVEDAD"),
        DropiOrder(dropi_id="D2", status="CON NOVEDAD"),
    ])
    report = await sweep(session_factory, dropi)
    assert [i["order_id"] for i in report["novelty_unanswered"]] == [stale]
    assert report["novelty_unanswered"][0]["hours_waiting"] >= 24


# ---- duplicates ----------------------------------------------------------------------------


async def link(session_factory, order_id, name, dropi_id):
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.shopify_name, order.dropi_order_id = name, dropi_id
        await s.commit()


async def test_duplicate_incident_can_be_cancelled(client, session_factory, auth):
    first = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=1)
    dup = await make_order(session_factory, status=OrderStatus.INCIDENT, shopify_id=2)
    await link(session_factory, first, "#1117", "555")
    await link(session_factory, dup, "#1118", "555")
    r = await client.post(f"/api/orders/{dup}/actions", json={"action": "cancel"}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert r.json()["status_reason"] == "Duplicado de #1117 (misma orden Dropi 555)"


async def test_normal_incident_still_rejected(client, session_factory, auth):
    solo = await make_order(session_factory, status=OrderStatus.INCIDENT, shopify_id=1)
    await link(session_factory, solo, "#1117", "555")
    r = await client.post(f"/api/orders/{solo}/actions", json={"action": "cancel"}, headers=auth)
    assert r.status_code == 409


async def test_duplicate_confirm_still_rejected(client, session_factory, auth):
    first = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=1)
    dup = await make_order(session_factory, status=OrderStatus.INCIDENT, shopify_id=2)
    await link(session_factory, first, "#1117", "555")
    await link(session_factory, dup, "#1118", "555")
    r = await client.post(f"/api/orders/{dup}/actions", json={"action": "confirm"}, headers=auth)
    assert r.status_code == 409


async def test_agent_cancels_duplicate_only(mcp_db, session_factory):  # noqa: F811
    first = await make_order(session_factory, status=OrderStatus.IN_TRANSIT, shopify_id=1)
    dup = await make_order(session_factory, status=OrderStatus.DISPATCHED, shopify_id=2)
    solo = await make_order(session_factory, status=OrderStatus.INCIDENT, shopify_id=3)
    await link(session_factory, first, "#1117", "555")
    await link(session_factory, dup, "#1118", "555")
    await link(session_factory, solo, "#1119", "777")
    data = await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1118",
                      accion="cancelar")
    assert data["estado"] == "cancelled" and "Duplicado de #1117" in data["motivo"]
    with pytest.raises(Exception, match="ya no admite"):
        await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1119",
                   accion="cancelar")
