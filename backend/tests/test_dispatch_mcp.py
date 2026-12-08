"""Dispatch looks for the order in Dropi before creating it (Shopify uploads orders on its own)."""

from app import worker
from app.models import Order, OrderEvent, OrderStatus
from app.services.dropi import DropiOrder
from tests.test_risk_dispatch import FakeDropi, load, patch_worker
from tests.test_whatsapp import make_order


class LookupDropi(FakeDropi):
    def __init__(self, existing=None, fail_find=False, current=None):
        super().__init__()
        self.existing = existing or []
        self.fail_find = fail_find
        self.current = current or []
        self.lookups = 0

    async def find_orders(self, phone, name="", days=10):
        self.lookups += 1
        if self.fail_find:
            raise TimeoutError("mcp down")
        return self.existing

    async def get_orders(self, ids):
        return [o for o in self.current if o.dropi_id in ids]


def types(order: Order) -> list[str]:
    return [e.type for e in order.events]


def traces(order: Order) -> list[OrderEvent]:
    return [e for e in order.events if e.type == "tool_call"]


async def test_links_pending_dropi_order_instead_of_creating(session_factory, monkeypatch):
    dropi = LookupDropi([DropiOrder("88000002", "PENDIENTE CONFIRMACION")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)

    assert await worker.dispatch_confirmed({}) == 1
    assert dropi.created == []
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    assert order.dropi_order_id == "88000002"
    assert order.status_reason == "Confirmar en Dropi: pedido 88000002"
    linked = next(e for e in order.events if e.type == "dropi_linked")
    assert linked.data == {"dropi_id": "88000002", "status": "PENDIENTE CONFIRMACION"}
    needs = next(e for e in order.events if e.type == "dropi_needs_confirmation")
    assert needs.data == {"dropi_id": "88000002"}
    (call,) = traces(order)
    assert call.source == "dispatch"
    assert (call.data["server"], call.data["tool"]) == ("dropi", "list_orders")
    assert call.data["ok"] is True
    # nothing else happens on later runs
    assert await worker.dispatch_confirmed({}) == 0 and dropi.lookups == 1


async def test_links_existing_order_and_follows_its_status(session_factory, monkeypatch):
    found = DropiOrder("555", "EN TRANSITO", tracking_code="T-1", carrier="ENVIA")
    dropi = LookupDropi([found])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, order_id)
    assert (order.status, order.dropi_order_id) == (OrderStatus.IN_TRANSIT, "555")
    assert (order.tracking_code, order.carrier) == ("T-1", "ENVIA")
    assert "dropi_needs_confirmation" not in types(order) and dropi.created == []


async def test_creates_when_dropi_has_nothing(session_factory, monkeypatch):
    dropi = LookupDropi([])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        (await s.get(Order, order_id)).raw = {
            "line_items": [{"title": "Crema Candela 300 ml", "price": "44950", "quantity": 2}]}
        await s.commit()
    assert await worker.dispatch_confirmed({}) == 1
    assert len(dropi.created) == 1
    order = await load(session_factory, order_id)
    assert (order.status, order.dropi_order_id) == (OrderStatus.AWAITING_GUIDE, "D-900")
    assert [t.data["tool"] for t in traces(order)] == [
        "list_orders", "quote_shipping", "create_order"]
    assert all(t.source == "dispatch" and t.data["ok"] for t in traces(order))


async def test_failed_lookup_never_creates(session_factory, monkeypatch):
    dropi = LookupDropi(fail_find=True)
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 0
    assert await worker.dispatch_confirmed({}) == 0
    assert dropi.created == []
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED and order.dropi_order_id is None
    assert [t.data["ok"] for t in traces(order)] == [False]  # one trace, not one per minute


async def test_only_cancelled_match_goes_to_the_owner(session_factory, monkeypatch):
    dropi = LookupDropi([DropiOrder("77", "CANCELADO")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION and "cancelado en Dropi" in order.status_reason
    assert dropi.created == []


async def test_recheck_moves_on_once_dropi_confirmed(session_factory, monkeypatch):
    dropi = LookupDropi(current=[DropiOrder("88000002", "PENDIENTE CONFIRMACION")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.dropi_order_id = "88000002"
        order.status_reason = "Confirmar en Dropi: pedido 88000002"
        await s.commit()

    assert await worker.dispatch_confirmed({}) == 0  # still waiting for the owner
    assert (await load(session_factory, order_id)).status == OrderStatus.CONFIRMED

    dropi.current = [DropiOrder("88000002", "GUIA GENERADA", tracking_code="G-9")]
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.DISPATCHED
    assert not order.status_reason.startswith("Confirmar en Dropi")
    assert order.tracking_code == "G-9"
    assert dropi.created == []


async def test_list_orders_tool_error_never_creates(session_factory, monkeypatch):
    from contextlib import asynccontextmanager

    from mcp import types

    from app.config import Settings
    from app.services import dropi_mcp
    from app.services.dropi_mcp import DropiMcpSession, McpDropi
    from app.services.mcp_oauth import McpOAuth

    class ErrorClient:
        calls: list[str] = []

        async def call_tool(self, name, arguments):
            self.calls.append(name)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="Error interno de Dropi")],
                is_error=True,
            )

    client = ErrorClient()

    @asynccontextmanager
    async def connector(url, token):
        yield client

    dropi_mcp.set_connector(connector)
    try:
        settings = Settings(dropi_mcp_token="static-token", public_base_url="https://x.test")
        dropi = McpDropi(DropiMcpSession(McpOAuth(settings, session_factory), settings), settings)
        patch_worker(monkeypatch, session_factory, dropi)
        order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
        assert await worker.dispatch_confirmed({}) == 0
    finally:
        dropi_mcp.set_connector(None)
    assert "create_order" not in client.calls
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED and order.dropi_order_id is None
    (call,) = traces(order)
    assert call.data["tool"] == "list_orders" and call.data["ok"] is False
