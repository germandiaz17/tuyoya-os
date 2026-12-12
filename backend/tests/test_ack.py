"""Thank-you text right after the customer confirms or cancels by WhatsApp."""

import json

from sqlalchemy import select

from app import worker
from app.models import Message, MessageDirection, Order
from tests.test_whatsapp import (  # noqa: F401
    _settings_override,
    inbound_payload,
    make_order,
    sign,
    wa_settings,
)


class FakeText:
    configured = True

    def __init__(self):
        self.sent = []

    async def send_text(self, to, body):
        self.sent.append((to, body))
        return f"wamid.ACK{len(self.sent)}"


async def test_confirm_enqueues_ack_once(client, session_factory, queue):
    await make_order(session_factory)
    body = json.dumps(inbound_payload("wamid.K", "Sí, confirmo", kind="button")).encode()
    for _ in range(2):  # Meta retries: still one thank-you
        await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    acks = [j for j in queue.jobs if j[0] == "send_ack"]
    assert len(acks) == 1 and acks[0][1][1] == "confirm"


async def test_free_text_does_not_ack(client, session_factory, queue):
    await make_order(session_factory)
    body = json.dumps(inbound_payload("wamid.L", "¿Cuándo llega?")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert not [j for j in queue.jobs if j[0] == "send_ack"]


async def test_send_ack_texts_and_logs(session_factory, monkeypatch):
    fake = FakeText()
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    order_id = await make_order(session_factory)
    assert await worker.send_ack({}, order_id, "confirm") == "sent"
    to, text = fake.sent[-1]
    assert "confirmado" in text and "$" in text and not text.lower().startswith("hola")
    async with session_factory() as s:
        msg = (await s.execute(select(Message).where(Message.order_id == order_id))).scalar_one()
        assert msg.direction == MessageDirection.OUTBOUND and msg.body == text
        order = await s.get(Order, order_id)
        assert order is not None
    await worker.send_ack({}, order_id, "cancel")
    assert "cancelamos" in fake.sent[-1][1]


async def test_si_confirms_a_validated_order_whose_template_failed(client, session_factory, queue):
    """The confirmation template failed (order still VALIDATED) and the customer answered "Si"
    to a recap sent by hand: it must confirm, not wait for the assistant."""
    from app.models import OrderStatus

    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    body = json.dumps(inbound_payload("wamid.V", "Si")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.CONFIRMED
