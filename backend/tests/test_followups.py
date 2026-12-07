from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import worker
from app.config import Settings
from app.models import Message, Order, OrderEvent, OrderStatus
from app.services import notices as notices_service
from app.services import sweep
from tests.test_whatsapp import FakeWhatsApp, make_order

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


def cfg(**kw) -> Settings:
    return Settings(sync_auto_notices=kw.pop("auto", True), **kw)


async def setup(session_factory, status=OrderStatus.INCIDENT, hours=25, template="novedad_entrega",
                reply=None, sid=1):
    """An order whose notice went out `hours` ago, optionally answered by the customer."""
    oid = await make_order(session_factory, status=status, shopify_id=sid)
    async with session_factory() as s:
        order = await s.get(Order, oid, options=[selectinload(Order.events)])
        order.shopify_name = "#1121"
        order.customer_name = "Natalia"
        order.phone = "3150000000"
        order.tracking_code = "TRK1"
        at = NOW - timedelta(hours=hours)
        order.events.append(OrderEvent(type="notice_sent", source="owner", created_at=at,
                                       data={"template": template, "reason": "no salió nadie"}))
        if reply:
            order.events.append(OrderEvent(type="customer_reply", source="whatsapp",
                                           created_at=at + timedelta(hours=1),
                                           data={"text": reply}))
        await s.commit()
    return oid


async def run(session_factory, **kw):
    async with session_factory() as s:
        return await sweep.run_followups(s, cfg(**kw), NOW)


async def events(session_factory, oid, type_):
    async with session_factory() as s:
        rows = await s.execute(select(OrderEvent).where(OrderEvent.order_id == oid,
                                                        OrderEvent.type == type_))
        return list(rows.scalars())


class CountingWhatsApp(FakeWhatsApp):
    async def send_template(self, to, name, language, params):
        await super().send_template(to, name, language, params)
        return f"wamid.{len(self.sent)}"


def fake_wa(monkeypatch):
    fake = CountingWhatsApp()
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: fake)
    return fake


def fake_push(monkeypatch):
    pushed = []

    async def send_push(session, settings, payload):
        pushed.append(payload)
        return 1

    monkeypatch.setattr(sweep, "send_push", send_push)
    return pushed


async def test_resends_same_template_once_at_24h(session_factory, monkeypatch):
    fake, _ = fake_wa(monkeypatch), fake_push(monkeypatch)
    oid = await setup(session_factory, hours=25, template="direccion_no_encontrada")
    assert (await run(session_factory))["resent"] == 1
    assert (await run(session_factory))["resent"] == 0  # rerun: nothing more
    assert [s[1] for s in fake.sent] == ["direccion_no_encontrada"]
    assert len(await events(session_factory, oid, "followup_resent")) == 1
    async with session_factory() as s:
        assert len((await s.execute(select(Message))).scalars().all()) == 1


async def test_nothing_before_24h(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    await setup(session_factory, hours=10)
    assert await run(session_factory) == {"resent": 0, "alerts": 0}
    assert not fake.sent and not pushed


async def test_office_notice_is_resent(session_factory, monkeypatch):
    fake, _ = fake_wa(monkeypatch), fake_push(monkeypatch)
    await setup(session_factory, status=OrderStatus.AT_OFFICE, template="pedido_en_oficina")
    assert (await run(session_factory))["resent"] == 1
    assert fake.sent[0][1] == "pedido_en_oficina"


async def test_customer_reply_stops_followup(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    await setup(session_factory, hours=60, reply="mañana a las 3")
    assert await run(session_factory) == {"resent": 0, "alerts": 0}
    assert not fake.sent and not pushed


async def test_alert_at_48h_once_even_if_resent(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    oid = await setup(session_factory, hours=49)
    assert await run(session_factory) == {"resent": 1, "alerts": 1}
    assert await run(session_factory) == {"resent": 0, "alerts": 0}
    assert len(pushed) == 1 and len(fake.sent) == 1
    body = pushed[0]["body"]
    assert "#1121 Natalia: 48 h sin responder la novedad, llámala al 3150000000" in body
    assert len(await events(session_factory, oid, "followup_alert")) == 1


async def test_alert_fires_without_auto_notices_but_no_customer_send(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    await setup(session_factory, hours=50)
    assert await run(session_factory, auto=False) == {"resent": 0, "alerts": 1}
    assert not fake.sent and len(pushed) == 1


async def test_max_two_resends_per_status(session_factory, monkeypatch):
    fake, _ = fake_wa(monkeypatch), fake_push(monkeypatch)
    oid = await setup(session_factory, hours=30)
    assert (await run(session_factory))["resent"] == 1
    # the owner notices again by hand a day later: a new notice, one more re-send allowed
    async with session_factory() as s:
        order = await s.get(Order, oid, options=[selectinload(Order.events)])
        order.events.append(OrderEvent(type="notice_sent", source="owner",
                                       created_at=NOW - timedelta(hours=26),
                                       data={"template": "novedad_entrega", "reason": "x"}))
        await s.commit()
    assert (await run(session_factory))["resent"] == 1
    async with session_factory() as s:
        order = await s.get(Order, oid, options=[selectinload(Order.events)])
        order.events.append(OrderEvent(type="notice_sent", source="owner",
                                       created_at=NOW - timedelta(hours=25),
                                       data={"template": "novedad_entrega", "reason": "y"}))
        await s.commit()
    assert (await run(session_factory))["resent"] == 0  # cap reached
    assert len(fake.sent) == 2


async def test_closed_orders_are_skipped(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    closed = (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.RETURNING)
    for i, status in enumerate(closed):
        oid = await setup(session_factory, status=status, hours=72, sid=i + 1)
        assert oid
    assert await run(session_factory) == {"resent": 0, "alerts": 0}
    assert not fake.sent and not pushed


async def test_declined_order_is_skipped(session_factory, monkeypatch):
    fake, pushed = fake_wa(monkeypatch), fake_push(monkeypatch)
    await setup(session_factory, hours=72, reply="ya no lo quiero, devuelvan")
    assert await run(session_factory) == {"resent": 0, "alerts": 0}
    assert not fake.sent and not pushed


async def test_worker_job_runs_followups(session_factory, monkeypatch):
    fake_wa(monkeypatch), fake_push(monkeypatch)
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: cfg())
    await setup(session_factory, hours=1)
    assert (await worker.follow_up_notices({})).startswith("resent=")
    assert worker.follow_up_notices in worker.WorkerSettings.functions
    names = {c.name for c in worker.WorkerSettings.cron_jobs}
    assert "cron:follow_up_notices" in names or "follow_up_notices" in names
