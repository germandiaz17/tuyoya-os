"""Fallback when the assistant is down, and the hourly re-review of waiting orders."""

from datetime import timedelta

from sqlalchemy import select

from app import worker
from app.models import Message, Order, OrderEvent, OrderStatus
from app.services.orders import upsert_from_shopify
from app.services.shopify import ParsedOrder
from tests.test_assistant import TextWhatsApp, events_of, order_with_reply
from tests.test_whatsapp import PHONE, FakeRedis, wa_settings

DANNY = "Arboleda campestre Conjuntos Payande Torre 19 apto 204"


class Off:
    configured = False


class Broken:
    configured = True

    async def run(self, *args, **kwargs):
        raise RuntimeError("credit balance is too low")


def setup_worker(monkeypatch, session_factory, assistant):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings(anthropic_api_key="k"))
    monkeypatch.setattr(worker, "get_assistant", lambda: assistant)
    wa = TextWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: wa)
    return wa


async def danny_order(session_factory, text=DANNY, **fields):
    order_id, message_id = await order_with_reply(session_factory, text)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.customer_name = fields.get("customer_name", "Danny Pérez")
        order.city = "Ibagué"
        order.department = "Tolima"
        order.address1 = fields.get("address1", "Arboleda campestre")
        order.address2 = ""
        await s.commit()
    return order_id, message_id


async def test_reply_validates_when_assistant_is_not_configured(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Off())
    order_id, message_id = await danny_order(session_factory)
    redis = FakeRedis()

    result = await worker.answer_customer({"redis": redis}, order_id, message_id)

    assert result == "fallback_validated"
    assert redis.jobs[0][:2] == ("send_confirmation", (order_id, True))
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.VALIDATED
        assert order.address2 == DANNY
        # kept like a panel edit, so a Shopify update does not overwrite it
        assert order.raw["tuyos_edit"]["address2"] == DANNY
    applied = (await events_of(session_factory, "reply_applied"))[0]
    assert applied.source == "system" and applied.data["fields"] == ["address2"]
    assert applied.data["text"] == DANNY


async def test_reply_validates_when_the_assistant_raises(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Broken())
    order_id, message_id = await danny_order(session_factory)
    redis = FakeRedis()

    result = await worker.answer_customer({"redis": redis}, order_id, message_id)

    assert result == "fallback_validated"  # the exception is not re-raised
    assert redis.jobs[0][:2] == ("send_confirmation", (order_id, True))
    assert await events_of(session_factory, "assistant_failed")


async def test_unhelpful_reply_keeps_current_behavior(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Off())
    order_id, message_id = await danny_order(session_factory, text="ok gracias")
    assert await worker.answer_customer({"redis": FakeRedis()}, order_id, message_id) == (
        "not_configured"
    )
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert (order.status, order.address2) == (OrderStatus.NEEDS_INFO, "")
    assert not await events_of(session_factory, "reply_applied")


async def test_unhelpful_reply_still_raises_when_assistant_fails(session_factory, monkeypatch):
    import pytest

    setup_worker(monkeypatch, session_factory, Broken())
    order_id, message_id = await danny_order(session_factory, text="ok gracias")
    with pytest.raises(RuntimeError):
        await worker.answer_customer({"redis": FakeRedis()}, order_id, message_id)


async def test_surname_reply_completes_the_name(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Off())
    order_id, message_id = await order_with_reply(session_factory, "Rodríguez")
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.customer_name = "Martha"
        await s.commit()
    redis = FakeRedis()
    assert await worker.answer_customer({"redis": redis}, order_id, message_id) == (
        "fallback_validated"
    )
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.customer_name == "Martha Rodríguez"
        assert order.status == OrderStatus.VALIDATED


async def test_fallback_joins_replies_sent_after_the_last_request(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Off())
    order_id, message_id = await danny_order(session_factory, text="Conjuntos Payande Torre 19")
    async with session_factory() as s:
        asked = OrderEvent(order_id=order_id, type="missing_data_requested", source="system",
                           data={"fields": ["dirección completa"]})
        s.add(asked)
        await s.flush()
        old = await s.get(Message, message_id)
        old.created_at = asked.created_at + timedelta(minutes=1)
        later = Message(order_id=order_id, phone=PHONE, direction="inbound", body="apto 204",
                        external_id="wamid.in.second", status="received",
                        created_at=asked.created_at + timedelta(minutes=2))
        s.add(later)
        await s.commit()
        last_id = later.id
    result = await worker.answer_customer({"redis": FakeRedis()}, order_id, last_id)
    assert result == "fallback_validated"
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).address2.endswith("Torre 19 apto 204")


async def test_shopify_update_keeps_the_fallback_address(session_factory, monkeypatch):
    setup_worker(monkeypatch, session_factory, Off())
    order_id, message_id = await danny_order(session_factory)
    await worker.answer_customer({"redis": FakeRedis()}, order_id, message_id)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        parsed = ParsedOrder(
            shopify_id=order.shopify_id, shopify_name="#1", customer_name="Danny",
            phone=PHONE, department="Tolima", city="Ibagué", address1="Arboleda campestre",
            address2="", quantity=1, total=order.total, currency="COP", tags=set(),
        )
        refreshed, _ = await upsert_from_shopify(s, parsed, {"line_items": []}, set())
        assert refreshed.address2 == DANNY


# --- revalidate_waiting (hourly) ---


async def waiting_order(session_factory, **fields) -> int:
    order_id, _ = await order_with_reply(session_factory, "hola")
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        for key, value in fields.items():
            setattr(order, key, value)
        await s.commit()
    return order_id


async def test_revalidate_waiting_validates_and_queues_confirmation(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    # Data is complete but the order never left needs_info (e.g. a fix with no trigger).
    order_id = await waiting_order(session_factory)
    redis = FakeRedis()

    assert await worker.revalidate_waiting({"redis": redis}) == 1

    assert redis.jobs[0][0] == "send_confirmation" and redis.jobs[0][1] == (order_id,)
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.VALIDATED


async def test_revalidate_waiting_is_quiet_for_orders_still_missing_data(
    session_factory, monkeypatch
):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    order_id = await waiting_order(session_factory, customer_name="Ana")
    async with session_factory() as s:
        s.add(OrderEvent(order_id=order_id, type="missing_data", source="system",
                         data={"fields": ["apellido"]}))
        s.add(OrderEvent(order_id=order_id, type="missing_data_requested", source="system",
                         data={"fields": ["apellido"]}))
        await s.commit()
    redis = FakeRedis()

    assert await worker.revalidate_waiting({"redis": redis}) == 0
    assert await worker.revalidate_waiting({"redis": redis}) == 0

    assert redis.jobs == []  # no send_missing_info for the same missing fields
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.NEEDS_INFO
        events = (await s.execute(select(OrderEvent).where(
            OrderEvent.order_id == order_id,
            OrderEvent.type == "missing_data_requested"))).scalars()
        assert len(list(events)) == 1  # never asked again


async def test_revalidate_waiting_asks_again_only_when_the_fields_change(
    session_factory, monkeypatch
):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    order_id = await waiting_order(session_factory, customer_name="Ana", address2="")
    async with session_factory() as s:
        s.add(OrderEvent(order_id=order_id, type="missing_data", source="system",
                         data={"fields": ["dirección completa"]}))
        await s.commit()
    redis = FakeRedis()
    assert await worker.revalidate_waiting({"redis": redis}) == 0
    assert [j[0] for j in redis.jobs] == ["send_missing_info"]


async def test_revalidate_waiting_ignores_other_statuses_and_is_registered(
    session_factory, monkeypatch
):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    await waiting_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    redis = FakeRedis()
    assert await worker.revalidate_waiting({"redis": redis}) == 0 and redis.jobs == []
    assert worker.revalidate_waiting in worker.WorkerSettings.functions
    cron_names = {c.name for c in worker.WorkerSettings.cron_jobs}
    assert "cron:revalidate_waiting" in cron_names or "revalidate_waiting" in cron_names
