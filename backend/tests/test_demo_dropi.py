from pathlib import Path

import pytest

from app.services.demo_dropi import (
    CATALOG,
    DEMO_TOOLS,
    MENU,
    NEXT,
    DemoDropi,
    DemoMcpSession,
    DemoStore,
    MemoryStore,
    fingerprint_kind,
    is_demo_dropi_id,
)
from app.services.dropi import DropiOrderRequest
from app.services.dropi_mcp import McpToolResult
from app.services.dropi_status import classify, normalize
from tests.demo_support import demo_env  # noqa: F401

FIXTURE = Path(__file__).parent / "fixtures" / "dropi_statuses.txt"


def request(number="#9500", phone="3000000150", city="Bogotá", product=2106565, price=74900):
    return DropiOrderRequest(
        name="Laura", surname="Gómez Ruiz", phone=phone, address="Carrera 15 # 85-20, Chicó",
        department="Bogotá D.C.", city=city, products=[{"id": product, "price": price,
                                                          "quantity": 1}],
        shop_order_id="1", shop_order_number=number,
    )


def make(real=None):
    session = DemoMcpSession(MemoryStore(), real=real)
    return session, DemoDropi(session)


def test_status_menu_is_real_dropi_text():
    real = {normalize(line) for line in FIXTURE.read_text().splitlines() if line.strip()}
    for text in MENU:
        assert text in real, text
        assert classify(text) is not None, text
    assert set(NEXT) <= set(MENU) and set(NEXT.values()) <= set(MENU)


def test_demo_ids():
    assert is_demo_dropi_id("900000001") and is_demo_dropi_id(900000123)
    assert not is_demo_dropi_id("88000002") and not is_demo_dropi_id("")


async def test_create_and_get_order_through_the_real_client():
    session, dropi = make()
    assert dropi.configured is True and await dropi.wallet_balance() == 184500
    created = await dropi.create_order(request())
    assert created.dropi_id == "900000001" and created.status == "PENDIENTE"
    again = await dropi.create_order(request())  # same shop_order_number: same order
    assert again.dropi_id == created.dropi_id
    other = await dropi.create_order(request(number="#9501"))
    assert other.dropi_id == "900000002"
    (found,) = await dropi.get_orders([created.dropi_id])
    assert (found.status, found.tracking_code, found.carrier) == ("PENDIENTE", None, None)
    await session.store.set_status(created.dropi_id, "GUIA GENERADA")
    (found,) = await dropi.get_orders([created.dropi_id])
    assert found.status == "GUIA GENERADA"
    assert found.tracking_code.startswith("9") and len(found.tracking_code) == 12
    assert found.carrier == "ENVIA"
    assert await dropi.get_orders(["900009999"]) == []


async def test_find_orders_by_phone_and_name():
    _, dropi = make()
    created = await dropi.create_order(request(phone="3000000150"))
    (found,) = await dropi.find_orders("3000000150")
    assert found.dropi_id == created.dropi_id and found.status == "PENDIENTE"
    assert await dropi.find_orders("3000000151") == []
    assert [o.dropi_id for o in await dropi.find_orders("", name="laura gomez")] == [
        created.dropi_id]


async def test_create_order_validations_are_errors_in_spanish():
    session, _ = make()
    base = {"name": "A", "surname": "B", "dir": "Calle 1", "state": "X", "city": "BOGOTA",
            "phone": "3000000150", "rate_type": "CON RECAUDO",
            "products": [{"id": 2106565, "price": 1, "quantity": 1}]}
    ok = await session.call_tool("create_order", base)
    assert not ok.is_error and ok.data["status"] == "PENDIENTE" and ok.data["total"] == 1
    for change in ({"city": "ATLANTIS"}, {"phone": "123"}, {"surname": ""},
                   {"products": [{"id": 5, "price": 1, "quantity": 1}]}, {"products": []}):
        bad = await session.call_tool("create_order", {**base, **change, "shop_order_number": "z"})
        assert bad.is_error and bad.text.startswith("Error:"), change
    missing = await session.call_tool("get_order", {"id": "900000777"})
    assert missing.is_error and "No se encontró la orden 900000777" in missing.text
    unknown = await session.call_tool("nope", {})
    assert unknown.is_error and unknown.text == "Unknown tool: nope"


async def test_fingerprint_safe_risky_and_missing():
    _, dropi = make()
    safe = await dropi.fingerprint("+573000000104")
    assert (safe.delivery_probability, safe.return_probability) == (87, 12)
    assert safe.risk_label == "Segura"
    risky = await dropi.fingerprint("3000000103")
    assert risky.return_probability == 82 and risky.risk_label == "Riesgosa"
    assert (await dropi.fingerprint("3000000955")).return_probability == 82
    assert await dropi.fingerprint("3000000102") is None
    assert [fingerprint_kind(p) for p in ("3000000103", "3000000102", "3000000104")] == [
        "riesgosa", "sin_huella", "segura"]


async def test_quote_shipping_excludes_veloces_and_stays_under_the_cap():
    session, dropi = make()
    for city, dept in (("Bogotá", "Bogotá D.C."), ("Fusagasugá", "Cundinamarca"),
                       ("Bello", "Antioquia")):
        quotes = await dropi.quote_shipping(
            city, dept, [{"id": 2106565, "price": 74900, "quantity": 1}])
        assert [q.carrier for q in quotes] == ["ENVIA", "TCC", "INTERRAPIDISIMO", "COORDINADORA"]
        assert quotes[0].carrier_id == 1
        assert all(13900 <= quotes[0].cost <= 18900 for _ in quotes[:1])
        assert max(q.cost for q in quotes) < 30000
        assert quotes[1].cost == quotes[0].cost + 900 + 1498.5
    raw = await session.call_tool("search_cities", {"name": "bogota"})
    assert raw.data["count"] == 1 and raw.data["items"][0]["cod_dane"] == "11001000"
    assert await dropi.quote_shipping("Atlantis", "", []) == []


async def test_every_tool_answers_in_toon_that_parses():
    session, _ = make()
    await session.call_tool("create_order", {
        "name": "A", "surname": "B", "dir": "Calle 1", "state": "X", "city": "CALI",
        "phone": "3000000150", "products": [{"id": 1893918, "price": 189900, "quantity": 1}]})
    expectations = {
        "list_orders": ("items", 1),
        "list_departments": ("items", 7),
        "list_carriers": ("carriers", 5),
        "list_products": ("items", len(CATALOG)),
        "list_categories": ("items", 3),
        "list_statuses": ("items", len(MENU)),
    }
    for tool, (key, n) in expectations.items():
        result = await session.call_tool(tool, {})
        assert isinstance(result, McpToolResult) and not result.is_error, tool
        assert len(result.data[key]) == n, tool
        assert 60 <= result.ms <= 240
    order = (await session.call_tool("list_orders", {})).data["items"][0]
    assert set(order) == {"order_id", "status", "customer_name", "customer_phone", "city",
                          "total", "currency", "payment_method", "shipping_company",
                          "rate_type", "created_at"}
    assert order["order_id"] == "900000001" and order["rate_type"] == "CON RECAUDO"
    detail = (await session.call_tool("get_order", {"id": "900000001"})).data
    assert detail["customer"]["city"] == "CALI" and detail["items"][0]["subtotal"] == 189900
    assert detail["total"] == 189900 and detail["currency"] == "COP"
    listing = (await session.call_tool("list_orders", {"text_to_search": "zzz"})).data
    assert listing["items"] == [] and listing["count"] == 0
    assert listing["applied_range"]["defaulted"] is True
    names = [t["name"] for t in await session.list_tools()]
    assert names == [t["name"] for t in DEMO_TOOLS] and len(names) == 11


async def test_calls_are_logged_with_short_phones():
    session, dropi = make()
    await dropi.fingerprint("3000000104")
    await dropi.find_orders("3000000104")
    log = (await session.store.load())["log"]
    assert [c["tool"] for c in log] == ["get_customer_fingerprint_profile", "list_orders"]
    assert log[0]["args"]["phone"] == "0104" and log[1]["args"]["text_to_search"] == "0104"
    assert all(c["simulated"] and c["ok"] for c in log)
    assert [c["seq"] for c in log] == [1, 2]
    assert [c["seq"] for c in await session.store.calls_since(1)] == [2]


class FakeReal:
    configured = True

    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append(name)
        return McpToolResult(tool=name, text=f"real: {name}", data={}, ms=5)

    async def list_tools(self):
        return [{"name": "real_tool", "description": ""}]


async def test_hybrid_routing_sends_lookups_to_the_real_mcp_but_never_orders():
    real = FakeReal()
    session, _ = make(real)
    assert session.mode == "hybrid" and session.real_connected
    for name in ("search_cities", "list_departments", "list_carriers", "quote_shipping",
                 "list_products", "list_categories", "list_statuses"):
        await session.call_tool(name, {})
    assert real.calls == ["search_cities", "list_departments", "list_carriers",
                          "quote_shipping", "list_products", "list_categories",
                          "list_statuses"]
    real.calls.clear()
    created = await session.call_tool("create_order", {
        "name": "A", "surname": "B", "dir": "Calle 1", "state": "X", "city": "CALI",
        "phone": "3000000150", "products": [{"id": 2133430, "price": 99900, "quantity": 1}]})
    assert not created.is_error and real.calls == []
    # demo ids / phones stay simulated, anything else goes to the real account
    await session.call_tool("get_order", {"id": "900000001"})
    await session.call_tool("list_orders", {"text_to_search": "3000000150"})
    await session.call_tool("list_orders", {"text_to_search": "900000001"})
    await session.call_tool("get_customer_fingerprint_profile", {"phone": "3000000150"})
    assert real.calls == []
    await session.call_tool("get_order", {"id": "88000002"})
    await session.call_tool("list_orders", {"text_to_search": "3500000302"})
    await session.call_tool("get_customer_fingerprint_profile", {"phone": "3500000302"})
    assert real.calls == ["get_order", "list_orders", "get_customer_fingerprint_profile"]
    assert await session.list_tools() == [{"name": "real_tool", "description": ""}]
    flags = [c["simulated"] for c in (await session.store.load())["log"]]
    assert flags.count(False) == 7 + 3 and flags.count(True) == 5


async def test_memory_store_api():
    store = MemoryStore()
    rec = await store.add_order({"shop_order_number": "#1", "name": "A", "surname": "B",
                                 "phone": "3000000101", "products": []}, "PENDIENTE")
    assert rec["order_id"] == "900000001"
    assert (await store.add_order({"shop_order_number": "#1"}))["order_id"] == "900000001"
    assert await store.set_status("900000001", "EN TRANSITO") is not None
    assert await store.set_status("1", "EN TRANSITO") is None
    got = await store.get(900000001)
    assert got["status"] == "EN TRANSITO" and got["tracking_code"] is None
    assert [h["status"] for h in got["history"]] == ["PENDIENTE", "EN TRANSITO"]
    await store.set_status("900000001", "GUIA GENERADA", novelty="x")
    assert (await store.get("900000001"))["tracking_code"].startswith("9")
    assert [o["order_id"] for o in await store.orders()] == ["900000001"]
    for i in range(120):
        await store.log_call({"tool": "t", "i": i})
    state = await store.load()
    assert len(state["log"]) == 100 and state["seq"] == 120
    await store.clear()
    assert (await store.load())["orders"] == {} and (await store.load())["next_id"] == 900000001


async def test_db_store_persists_between_instances(session_factory):
    first, second = DemoStore(session_factory), DemoStore(session_factory)
    await first.add_order({"shop_order_number": "#7", "name": "A", "surname": "B",
                           "phone": "3000000101", "products": [], "total": 5}, "PENDIENTE")
    assert [o["order_id"] for o in await second.orders()] == ["900000001"]
    assert await second.log_call({"tool": "x"}) == 1
    assert await first.calls_since(0) == [{"tool": "x", "seq": 1}]
    await second.clear()
    assert await first.orders() == []


@pytest.mark.parametrize("name", ["get_order", "list_orders"])
async def test_get_order_without_args_is_an_error_not_a_crash(name):
    session, _ = make()
    result = await session.call_tool(name, {})
    assert isinstance(result.text, str)


async def test_get_dropi_is_the_simulator_only_in_demo(demo_env, monkeypatch):  # noqa: F811
    from app.config import get_settings
    from app.services import dropi
    from app.services.dropi import NullDropi, active_dropi_mcp, get_dropi

    assert isinstance(get_dropi(), DemoDropi) and get_dropi() is get_dropi()
    assert isinstance(active_dropi_mcp(), DemoMcpSession)
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    dropi.reset_clients()
    assert isinstance(get_dropi(), NullDropi)
    assert not isinstance(active_dropi_mcp(), DemoMcpSession)
