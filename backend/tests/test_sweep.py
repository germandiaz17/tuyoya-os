from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app import worker
from app.models import Message, Order, OrderEvent, OrderStatus, Setting
from app.services.dropi import DropiOrder, NullDropi, map_status
from app.services.sweep import run_sweep
from app.services.templates import OFFICE, get_template
from tests.test_whatsapp import PHONE, FakeWhatsApp, make_order, wa_settings

NOW = datetime(2026, 10, 27, 14, 0, tzinfo=UTC)


class CountingWhatsApp(FakeWhatsApp):
    async def send_template(self, to, name, language, params):
        await super().send_template(to, name, language, params)
        return f"wamid.{len(self.sent)}"


class FakeDropi:
    configured = True

    def __init__(self, orders, balance=100000):
        self.orders = {o.dropi_id: o for o in orders}
        self.balance = balance

    async def get_orders(self, ids):
        return [self.orders[i] for i in ids if i in self.orders]

    async def wallet_balance(self):
        return self.balance


async def shipped(session_factory, dropi_id="D1", status=OrderStatus.DISPATCHED, **kw):
    order_id = await make_order(session_factory, status=status, **kw)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.dropi_order_id = dropi_id
        await s.commit()
    return order_id


async def sweep(session_factory, dropi, whatsapp=None, now=NOW):
    async with session_factory() as s:
        return await run_sweep(s, dropi, whatsapp or FakeWhatsApp(), wa_settings(), now)


def test_status_mapping():
    assert map_status("En reparto").value == "in_transit"
    assert map_status("GUIA_GENERADA").value == "dispatched"
    assert map_status("RECLAME EN OFICINA").value == "at_office"
    assert map_status("NOVEDAD").value == "incident"
    assert map_status("???") is None


async def test_not_configured_skips(session_factory):
    report = await sweep(session_factory, NullDropi())
    assert report["configured"] is False and report["incidents"] == []


async def test_status_sync_and_incident(session_factory):
    order_id = await shipped(session_factory)
    dropi = FakeDropi([DropiOrder("D1", "NOVEDAD", "T-1", "ENVIA")])
    report = await sweep(session_factory, dropi)
    assert [i["name"] for i in report["incidents"]] == ["#1"]
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert (order.status, order.tracking_code, order.carrier) == (
            OrderStatus.INCIDENT, "T-1", "ENVIA")


async def test_stalled_uses_days_since_status_change(session_factory):
    await shipped(session_factory)
    dropi = FakeDropi([DropiOrder("D1", "DESPACHADA")])
    first = await sweep(session_factory, dropi)
    assert first["stalled"] == []  # first time we see this status
    later = await sweep(session_factory, dropi, now=NOW + timedelta(days=5))
    assert [i["days"] for i in later["stalled"]] == [5]


async def test_office_reminders_day_0_2_4_and_risk(session_factory):
    await shipped(session_factory)
    dropi = FakeDropi([DropiOrder("D1", "RECLAME EN OFICINA", "T-1", "INTERRAPIDISIMO")])
    wa = CountingWhatsApp()
    r0 = await sweep(session_factory, dropi, wa)
    assert r0["reminders_sent"] == 1 and wa.sent[0][1] == "recogida_oficina"
    assert wa.sent[0][3][:3] == ["Ana", "Interrapidisimo", "Medellín"]
    assert (await sweep(session_factory, dropi, wa, NOW + timedelta(days=1)))["reminders_sent"] == 0
    assert (await sweep(session_factory, dropi, wa, NOW + timedelta(days=2)))["reminders_sent"] == 1
    assert (await sweep(session_factory, dropi, wa, NOW + timedelta(days=4)))["reminders_sent"] == 1
    last = await sweep(session_factory, dropi, wa, NOW + timedelta(days=6))
    assert last["reminders_sent"] == 0 and last["at_office"][0]["risk"] is True
    assert len(wa.sent) == 3
    async with session_factory() as s:
        assert len((await s.execute(select(Message))).scalars().all()) == 3


async def test_delivered_closes_and_wallet_low(session_factory):
    order_id = await shipped(session_factory)
    dropi = FakeDropi([DropiOrder("D1", "ENTREGADO")], balance=20000)
    report = await sweep(session_factory, dropi)
    assert report["wallet"] == {"balance": 20000, "low": True}
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.DELIVERED
        types = (await s.execute(select(OrderEvent.type).where(
            OrderEvent.order_id == order_id))).scalars().all()
        assert "dropi_status" in types


async def test_missing_in_dropi_reported(session_factory):
    await shipped(session_factory, dropi_id="GONE")
    report = await sweep(session_factory, FakeDropi([]))
    assert report["missing_in_dropi"] == ["#1"]


async def test_worker_job_stores_report(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "get_whatsapp", lambda: FakeWhatsApp())
    monkeypatch.setattr(worker, "get_dropi", lambda: FakeDropi([], balance=50000))
    assert await worker.sweep_shipments({}) == "ok"
    monkeypatch.setattr(worker, "get_dropi", lambda: NullDropi())
    assert await worker.sweep_shipments({}) == "not_configured"
    async with session_factory() as s:
        assert (await s.get(Setting, "last_sweep")).value["configured"] is False


async def test_sweep_api(client, queue, auth, session_factory):
    assert (await client.get("/api/sweeps/last", headers=auth)).json() == {}
    assert (await client.post("/api/sweeps/run", headers=auth)).status_code == 202
    assert queue.jobs[-1][0] == "sweep_shipments"


def test_render_office():
    office = get_template("recogida_oficina", OFFICE)
    text = office.render(["Ana", "Envia", "Bogotá", "T1", "$52.900"])
    assert "oficina de Envia en Bogotá" in text and "$52.900" in text and PHONE


async def test_report_lists_awaiting_guide_stalled_and_returning(session_factory):
    await shipped(session_factory, "D1", OrderStatus.CONFIRMED)
    await shipped(session_factory, "D2", OrderStatus.IN_TRANSIT, shopify_id=2)
    dropi = FakeDropi([DropiOrder("D1", "PENDIENTE"), DropiOrder("D2", "DEVOLUCION EN TRANSITO")])
    first = await sweep(session_factory, dropi)
    assert first["awaiting_guide_stalled"] == []  # just seen: not stalled yet
    assert [i["status"] for i in first["returning"]] == ["DEVOLUCION EN TRANSITO"]
    later = await sweep(session_factory, dropi, now=NOW + timedelta(days=2))
    assert [i["status"] for i in later["awaiting_guide_stalled"]] == ["PENDIENTE"]
