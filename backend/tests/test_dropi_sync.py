"""apply_shipment rules (C3), sync_shipments (C4) and dispatch linking."""

from datetime import UTC, datetime

from app import worker
from app.models import Order, OrderStatus
from app.services.dropi import DropiOrder
from app.services.shipments import apply_shipment
from app.services.sweep import sync_shipments
from tests.test_dispatch_mcp import LookupDropi
from tests.test_risk_dispatch import load, patch_worker
from tests.test_sweep import FakeDropi, shipped
from tests.test_whatsapp import make_order, wa_settings

NOW = datetime(2026, 12, 5, 14, 0, tzinfo=UTC)


def _order(status=OrderStatus.CONFIRMED, reason=None, phone="+573001112233"):
    return Order(shopify_id=1, shopify_name="#1", status=status, status_reason=reason,
                 customer_name="Ana Pérez", phone=phone, dropi_order_id="D1", events=[])


def _types(order):
    return [e.type for e in order.events]


# ---- apply_shipment ---------------------------------------------------------------------


def test_pendiente_is_awaiting_guide_without_customer_notice():
    o = _order()
    assert apply_shipment(o, "PENDIENTE") == []
    assert o.status == OrderStatus.AWAITING_GUIDE
    assert o.dropi_status == "PENDIENTE"
    assert o.status_reason == "Dropi: PENDIENTE"
    assert apply_shipment(o, "GENERANDO GUIA", "T-1") == []  # still no notice, even with a guide


def test_pendiente_confirmacion_keeps_confirmed_and_asks_the_owner():
    o = _order(OrderStatus.CONFIRMED)
    assert apply_shipment(o, "PENDIENTE CONFIRMACION", dropi_id="99") == []
    assert o.status == OrderStatus.CONFIRMED
    assert o.status_reason == "Confirmar en Dropi: pedido 99"
    apply_shipment(o, "PENDIENTE_CONFIRMACION", dropi_id="99")
    assert _types(o).count("dropi_needs_confirmation") == 1
    assert _types(o).count("dropi_status") == 1


def test_cancelled_in_tuyos_but_shipping_in_dropi_is_an_exception():
    o = _order(OrderStatus.CANCELLED)
    assert apply_shipment(o, "EN TRANSITO") == []
    assert o.status == OrderStatus.EXCEPTION
    assert o.status_reason == (
        "Cancelado en TuyOS pero Dropi lo tiene en EN TRANSITO: anúlalo en Dropi")
    done = _order(OrderStatus.CANCELLED)
    apply_shipment(done, "CANCELADO")
    assert done.status == OrderStatus.CANCELLED


def test_non_dropi_exception_is_not_overwritten():
    o = _order(OrderStatus.EXCEPTION, "R4: pérdida alta si devuelve")
    assert apply_shipment(o, "EN TRANSITO") == []
    assert o.status == OrderStatus.EXCEPTION and o.status_reason.startswith("R4")
    assert "dropi_status" in _types(o)
    # an exception that came from Dropi does move on
    d = _order(OrderStatus.EXCEPTION, "Dropi: GUIA ANULADA")
    apply_shipment(d, "GUIA GENERADA")
    assert d.status == OrderStatus.DISPATCHED


def test_unknown_text_keeps_state_and_flags_the_event():
    o = _order(OrderStatus.IN_TRANSIT)
    assert apply_shipment(o, "ALGO NUEVO") == []
    assert o.status == OrderStatus.IN_TRANSIT
    event = next(e for e in o.events if e.type == "dropi_status")
    assert event.data["unknown"] is True
    info = _order(OrderStatus.IN_TRANSIT)
    apply_shipment(info, "FACTURADO")
    assert "unknown" not in next(e for e in info.events if e.type == "dropi_status").data
    assert info.status == OrderStatus.IN_TRANSIT


def test_delivered_stays_closed():
    o = _order(OrderStatus.DELIVERED)
    assert apply_shipment(o, "EN TRANSITO") == []
    assert o.status == OrderStatus.DELIVERED and o.dropi_status == "EN TRANSITO"


def test_out_for_delivery_variants_trigger_sale_a_reparto():
    for raw in ("EN REPARTO", "EN DISTRIBUCION URBANA", "En distribución", "DISTRIBUCIN",
                "ASIGNADO A COURIER"):
        o = _order(OrderStatus.IN_TRANSIT)
        o.tracking_code = "T"
        notices = apply_shipment(o, raw)
        assert ("sale_a_reparto", "") in notices, raw
        assert o.status == OrderStatus.IN_TRANSIT


def test_returning_never_notifies_and_returned_is_final():
    o = _order(OrderStatus.IN_TRANSIT)
    assert apply_shipment(o, "DEVOLUCION EN TRANSITO") == []
    assert o.status == OrderStatus.RETURNING
    apply_shipment(o, "DEVOLUCION")
    assert o.status == OrderStatus.RETURNED


def test_incident_notice_once_per_change():
    o = _order(OrderStatus.IN_TRANSIT)
    notices = apply_shipment(o, "NOVEDAD", novelty="CERRADO")
    assert notices and notices[0][0] == "novedad_entrega"
    assert o.status == OrderStatus.INCIDENT


# ---- sync_shipments ---------------------------------------------------------------------


async def test_sync_applies_changes_and_traces_only_on_change(session_factory):
    order_id = await shipped(session_factory, status=OrderStatus.CONFIRMED)
    dropi = FakeDropi([DropiOrder("D1", "PENDIENTE")])
    async with session_factory() as s:
        result = await sync_shipments(s, dropi, NOW, wa_settings())
    assert result["checked"] == 1
    assert result["changed"] == [
        {"name": "#1", "from": "confirmed", "to": "awaiting_guide", "dropi": "PENDIENTE"}]
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.AWAITING_GUIDE and order.dropi_status == "PENDIENTE"
    assert _types(order).count("tool_call") == 1

    async with session_factory() as s:  # nothing changed: nothing new in the history
        again = await sync_shipments(s, dropi, NOW, wa_settings())
    assert again["changed"] == [] and again["checked"] == 1
    assert _types(await load(session_factory, order_id)).count("tool_call") == 1

    dropi.orders["D1"] = DropiOrder("D1", "GUIA GENERADA", "T-9", "ENVIA")
    async with session_factory() as s:
        later = await sync_shipments(s, dropi, NOW, wa_settings())
    assert later["changed"][0]["to"] == "dispatched"
    order = await load(session_factory, order_id)
    assert (order.tracking_code, order.carrier) == ("T-9", "ENVIA")
    assert _types(order).count("tool_call") == 2


async def test_sync_notices_only_when_flag_is_on(session_factory):
    order_id = await shipped(session_factory, status=OrderStatus.CONFIRMED)
    dropi = FakeDropi([DropiOrder("D1", "GUIA GENERADA", "T-9", "ENVIA")])
    async with session_factory() as s:
        off = await sync_shipments(s, dropi, NOW, wa_settings())
    assert off["notices"] == []

    other = await shipped(session_factory, "D2", OrderStatus.CONFIRMED, shopify_id=2)
    dropi.orders["D2"] = DropiOrder("D2", "GUIA GENERADA", "T-8", "ENVIA")
    async with session_factory() as s:
        on = await sync_shipments(s, dropi, NOW, wa_settings(sync_auto_notices=True))
    # nothing was marked as sent while the flag was off, so both orders get their notice now
    assert on["notices"] == [
        (order_id, "pedido_despachado", ""), (other, "pedido_despachado", "")]


async def test_sync_unknown_missing_and_closed(session_factory):
    await shipped(session_factory, "D1", OrderStatus.IN_TRANSIT)
    await shipped(session_factory, "D2", OrderStatus.IN_TRANSIT, shopify_id=2)
    await shipped(session_factory, "D3", OrderStatus.DELIVERED, shopify_id=3)
    dropi = FakeDropi([DropiOrder("D1", "ESTADO RARO"), DropiOrder("D3", "EN TRANSITO")])
    async with session_factory() as s:
        result = await sync_shipments(s, dropi, NOW, wa_settings())
    assert result["checked"] == 1  # D3 is delivered: not even asked
    assert result["unknown"] == ["ESTADO RARO"]
    assert result["missing_in_dropi"] == ["#1"]  # D2 (make_order names every order "#1")


async def test_sync_checks_recent_cancelled_until_dropi_says_cancelado(session_factory):
    order_id = await shipped(session_factory, "D1", OrderStatus.CANCELLED)
    dropi = FakeDropi([DropiOrder("D1", "EN TRANSITO")])
    async with session_factory() as s:
        (await s.get(Order, order_id)).created_at = NOW
        await s.commit()
    async with session_factory() as s:
        result = await sync_shipments(s, dropi, NOW, wa_settings())
    assert result["checked"] == 1
    assert (await load(session_factory, order_id)).status == OrderStatus.EXCEPTION

    done = await shipped(session_factory, "D5", OrderStatus.CANCELLED, shopify_id=5)
    async with session_factory() as s:
        o = await s.get(Order, done)
        o.created_at, o.dropi_status = NOW, "CANCELADO"
        await s.commit()
    dropi.orders["D5"] = DropiOrder("D5", "CANCELADO")
    async with session_factory() as s:
        # only D1 (now an exception) is asked; D5 is already CANCELADO in Dropi
        assert (await sync_shipments(s, dropi, NOW, wa_settings()))["checked"] == 1


# ---- dispatch linking -------------------------------------------------------------------


async def test_dispatch_does_not_link_a_dropi_order_that_belongs_to_another(
    session_factory, monkeypatch
):
    dropi = LookupDropi([DropiOrder("88000004", "PENDIENTE CONFIRMACION")])
    patch_worker(monkeypatch, session_factory, dropi)
    first = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=1)
    assert await worker.dispatch_confirmed({}) == 1
    second = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    async with session_factory() as s:
        (await s.get(Order, second)).shopify_name = "#1118"
        (await s.get(Order, first)).shopify_name = "#1117"
        await s.commit()
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, second)
    assert order.status == OrderStatus.EXCEPTION and order.dropi_order_id is None
    assert order.status_reason == "posible duplicado de #1117 (Dropi 88000004): decide si se crea"
    assert dropi.created == []
    assert (await load(session_factory, first)).dropi_order_id == "88000004"


async def test_dispatch_links_the_free_candidate_when_another_is_taken(
    session_factory, monkeypatch
):
    dropi = LookupDropi([DropiOrder("1", "EN TRANSITO"), DropiOrder("2", "EN TRANSITO")])
    patch_worker(monkeypatch, session_factory, dropi)
    taken = await make_order(session_factory, status=OrderStatus.DISPATCHED, shopify_id=1)
    async with session_factory() as s:
        (await s.get(Order, taken)).dropi_order_id = "1"
        await s.commit()
    mine = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, mine)
    assert (order.dropi_order_id, order.status) == ("2", OrderStatus.IN_TRANSIT)


async def test_dispatch_pendiente_links_as_awaiting_guide(session_factory, monkeypatch):
    dropi = LookupDropi([DropiOrder("55", "PENDIENTE")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.AWAITING_GUIDE and order.dropi_order_id == "55"


async def test_sync_statuses_job_stores_last_sync(session_factory, monkeypatch):
    from app.models import Setting

    dropi = FakeDropi([DropiOrder("D1", "EN TRANSITO")])
    patch_worker(monkeypatch, session_factory, dropi)
    await shipped(session_factory, status=OrderStatus.DISPATCHED)
    assert await worker.sync_statuses({}) == "ok"
    async with session_factory() as s:
        row = await s.get(Setting, "last_status_sync")
    assert row.value["checked"] == 1 and row.value["changed"] == 1
