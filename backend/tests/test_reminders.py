from datetime import timedelta

from sqlalchemy import select

from app import worker
from app.models import Message, MessageDirection, Order, OrderStatus
from tests.test_whatsapp import FakeRedis, FakeWhatsApp, at, make_order, wa_settings


def patch(monkeypatch, session_factory, hour_utc=15):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    quiet = dict(quiet_before_hour=7, quiet_after_hour=21)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings(**quiet))
    monkeypatch.setattr(worker, "datetime", at(hour_utc))
    fake = FakeWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: fake)
    return fake


async def add_message(session_factory, order_id, direction, template=None):
    async with session_factory() as s:
        s.add(Message(order_id=order_id, phone="+573001112233", direction=direction,
                      template=template, body="x", status="sent"))
        await s.commit()


async def test_confirmation_schedules_reminders(session_factory, monkeypatch):
    patch(monkeypatch, session_factory)
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    redis = FakeRedis()
    assert await worker.send_confirmation({"redis": redis}, order_id) == "sent"
    steps = [(args[1], kw["_defer_by"]) for name, args, kw in redis.jobs
             if name == "remind_confirmation"]
    assert steps == [(1, timedelta(hours=12)), (2, timedelta(hours=24)), (3, timedelta(hours=48))]


async def test_reminder_sends_template_and_logs(session_factory, monkeypatch):
    fake = patch(monkeypatch, session_factory)
    order_id = await make_order(session_factory)
    await add_message(session_factory, order_id, MessageDirection.OUTBOUND, "confirmacion_pedido")
    assert await worker.remind_confirmation({}, order_id, 1) == "sent"
    to, name, _, params = fake.sent[0]
    assert name == "recordatorio_confirmacion"
    assert params == ["Ana", "2 x Crema Candela 300 ml"]
    async with session_factory() as s:
        from app.models import OrderEvent

        types = (await s.execute(select(OrderEvent.type).where(OrderEvent.order_id == order_id))
                 ).scalars().all()
        assert "reminder_sent" in types


async def test_reminder_skipped_if_not_waiting_or_customer_wrote(session_factory, monkeypatch):
    fake = patch(monkeypatch, session_factory)
    confirmed = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    assert await worker.remind_confirmation({}, confirmed, 1) == "skipped"
    active = await make_order(session_factory, shopify_id=3)
    await add_message(session_factory, active, MessageDirection.OUTBOUND, "confirmacion_pedido")
    await add_message(session_factory, active, MessageDirection.INBOUND)
    assert await worker.remind_confirmation({}, active, 1) == "customer_active"
    assert fake.sent == []


async def test_reminder_defers_in_quiet_hours(session_factory, monkeypatch):
    fake = patch(monkeypatch, session_factory, hour_utc=11)  # 06:00 Bogotá
    order_id = await make_order(session_factory)
    redis = FakeRedis()
    assert await worker.remind_confirmation({"redis": redis}, order_id, 1) == "deferred"
    assert fake.sent == [] and "_defer_until" in redis.jobs[0][2]


async def test_final_step_escalates_to_human(session_factory, monkeypatch):
    fake = patch(monkeypatch, session_factory)
    order_id = await make_order(session_factory)
    assert await worker.remind_confirmation({}, order_id, 3) == "escalated"
    assert fake.sent == []
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.EXCEPTION
