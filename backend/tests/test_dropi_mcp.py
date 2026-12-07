# ruff: noqa: E501  (fixtures copy Dropi's real output verbatim)
from contextlib import asynccontextmanager

import pytest
from mcp import types

from app.config import Settings
from app.services import dropi as dropi_module
from app.services import dropi_mcp
from app.services.dropi import DropiOrderRequest, NullDropi
from app.services.dropi_http import DropiError
from app.services.dropi_mcp import DropiMcpError, DropiMcpSession, McpDropi, parse_toon
from app.services.mcp_oauth import McpOAuth

GET_ORDER = """order_id: "88000001"
status: NOVEDAD
customer:
  name: Ana María Prueba Ruiz
  phone: "3000000301"
  address: "Calle 1 # 2-3, barrio Centro"
  city: BELLO
items[1]{product_id,product_name,qty,unit_price,subtotal}:
  2106565,CANDELA 300 ML + REGALO,1,74900,74900
total: 74900
currency: COP
created_at: "2026-11-30T21:47:54"
tracking_code: "000000000001"
"""

LIST_ORDERS = """items[1]{order_id,status,customer_name,customer_phone,city,total,currency,payment_method,shipping_company,rate_type,created_at}:
  "88000002",PENDIENTE CONFIRMACION,Rosa Prueba,"3000000302",LIBANO,99900,COP,"",ENVIA,CON RECAUDO,"2026-12-04T22:18:21"
count: 1
applied_range:
  from: 2026-12-01
  until: 2026-12-06
  defaulted: false
"""

FINGERPRINT = """buyer_type: Frecuente
risk_label: Segura
delivery_probability: 87.88
return_probability: 12.12
"""

CITIES = 'items[1]{id,department_id,name,cod_dane,zip_code}:\n  510,1,VILLAVICENCIO,"50001000",""\ncount: 1'

QUOTE = """carriers[9]{carrier,service,shipping_cost,insurance,trajectory,error}:
  VELOCES,normal,null,null,"",La transportadora no está disponible para este envío.
  ENVIA,normal,19105.5,null,NACIONAL,null
  TCC,normal,19825.4,1498.5,NACIONAL,null
count: 9
currency: COP
"""

CREATED = """order_id: "88000003"
status: PENDIENTE
total: 99900
currency: COP
created_at: "2026-12-05T00:59:09.797Z"
"""


# --- parse_toon -----------------------------------------------------------------------------


def test_parse_get_order():
    data = parse_toon(GET_ORDER)
    assert data["order_id"] == "88000001"
    assert data["status"] == "NOVEDAD"
    assert data["customer"] == {
        "name": "Ana María Prueba Ruiz",
        "phone": "3000000301",
        "address": "Calle 1 # 2-3, barrio Centro",
        "city": "BELLO",
    }
    assert data["items"] == [
        {
            "product_id": 2106565,
            "product_name": "CANDELA 300 ML + REGALO",
            "qty": 1,
            "unit_price": 74900,
            "subtotal": 74900,
        }
    ]
    assert data["total"] == 74900
    assert data["currency"] == "COP"
    assert data["created_at"] == "2026-11-30T21:47:54"
    assert data["tracking_code"] == "000000000001"


def test_parse_list_orders():
    data = parse_toon(LIST_ORDERS)
    assert data["items"] == [
        {
            "order_id": "88000002",
            "status": "PENDIENTE CONFIRMACION",
            "customer_name": "Rosa Prueba",
            "customer_phone": "3000000302",
            "city": "LIBANO",
            "total": 99900,
            "currency": "COP",
            "payment_method": "",
            "shipping_company": "ENVIA",
            "rate_type": "CON RECAUDO",
            "created_at": "2026-12-04T22:18:21",
        }
    ]
    assert data["count"] == 1
    assert data["applied_range"] == {
        "from": "2026-12-01",
        "until": "2026-12-06",
        "defaulted": False,
    }


def test_parse_fingerprint():
    assert parse_toon(FINGERPRINT) == {
        "buyer_type": "Frecuente",
        "risk_label": "Segura",
        "delivery_probability": 87.88,
        "return_probability": 12.12,
    }


def test_parse_search_cities():
    assert parse_toon(CITIES) == {
        "items": [
            {
                "id": 510,
                "department_id": 1,
                "name": "VILLAVICENCIO",
                "cod_dane": "50001000",
                "zip_code": "",
            }
        ],
        "count": 1,
    }


def test_parse_quote_shipping_nulls_and_commas():
    data = parse_toon(QUOTE)
    rows = data["carriers"]
    assert rows[0] == {
        "carrier": "VELOCES",
        "service": "normal",
        "shipping_cost": None,
        "insurance": None,
        "trajectory": "",
        "error": "La transportadora no está disponible para este envío.",
    }
    assert rows[1]["shipping_cost"] == 19105.5 and rows[1]["error"] is None
    assert rows[2]["insurance"] == 1498.5
    assert data["count"] == 9 and data["currency"] == "COP"


def test_parse_create_order():
    data = parse_toon(CREATED)
    assert data["order_id"] == "88000003"
    assert data["status"] == "PENDIENTE"
    assert data["total"] == 99900
    assert data["created_at"] == "2026-12-05T00:59:09.797Z"


def test_parse_edge_cases():
    assert parse_toon("") == {}
    assert parse_toon("No se encontró huella para este número") == {}
    assert parse_toon("items[0]{a,b}:\ncount: 0") == {"items": [], "count": 0}
    assert parse_toon('name: "say \\"hi\\", ok"')["name"] == 'say "hi", ok'
    assert parse_toon("code: 0123")["code"] == "0123"  # leading zero stays text
    assert parse_toon('{"a": 1}') == {"a": 1}


# --- session with a fake MCP connection -----------------------------------------------------


class FakeClient:
    def __init__(self, replies):
        self.replies = replies
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        reply = self.replies[name]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply(arguments)
        return types.CallToolResult(content=[types.TextContent(type="text", text=reply)])

    async def list_tools(self):
        return types.ListToolsResult(
            tools=[
                types.Tool(name="get_order", description="Trae un pedido", input_schema={}),
                types.Tool(name="list_orders", input_schema={}),
            ]
        )


@pytest.fixture
def fake(monkeypatch):
    """Install a fake MCP connector; returns (client, tokens_seen)."""
    client = FakeClient({})
    seen: list[str] = []

    @asynccontextmanager
    async def connector(url, token):
        seen.append(token)
        yield client

    dropi_mcp.set_connector(connector)
    yield client, seen
    dropi_mcp.set_connector(None)


@pytest.fixture
def mcp_session(session_factory):
    settings = Settings(dropi_mcp_token="static-token", public_base_url="https://x.test")
    return DropiMcpSession(McpOAuth(settings, session_factory), settings)


async def test_call_tool_parses_text(fake, mcp_session):
    client, seen = fake
    client.replies["get_order"] = GET_ORDER
    result = await mcp_session.call_tool("get_order", {"order_id": "88000001"})
    assert result.tool == "get_order" and not result.is_error
    assert result.text.startswith("order_id:")
    assert result.data["status"] == "NOVEDAD"
    assert seen == ["static-token"]
    assert client.calls == [("get_order", {"order_id": "88000001"})]


async def test_call_tool_prefers_structured_content(fake, mcp_session):
    client, _ = fake

    async def call(name, arguments):
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="status: X")],
            structured_content={"status": "Y"},
        )

    client.call_tool = call
    assert (await mcp_session.call_tool("get_order", {})).data == {"status": "Y"}


async def test_list_tools(fake, mcp_session):
    tools = await mcp_session.list_tools()
    assert tools == [
        {"name": "get_order", "description": "Trae un pedido"},
        {"name": "list_orders", "description": ""},
    ]


async def test_not_configured_without_any_login(session_factory):
    session = DropiMcpSession(McpOAuth(Settings(), session_factory), Settings())
    assert session.configured is False
    with pytest.raises(DropiMcpError):
        await session.call_tool("get_order", {})


async def test_configured_with_static_token(mcp_session):
    assert mcp_session.configured is True


async def test_401_refreshes_once_and_retries(fake, session_factory):
    settings = Settings(public_base_url="https://x.test")
    oauth = McpOAuth(settings, session_factory)
    refreshed = []
    tokens = iter(["old", "new"])

    async def access_token():
        return next(tokens)

    async def refresh(force=False):
        refreshed.append(force)

    oauth.access_token, oauth.refresh = access_token, refresh
    client, seen = fake
    state = {"n": 0}

    def reply(_):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("Client error '401 Unauthorized' for url")
        return FINGERPRINT

    client.replies["get_customer_fingerprint_profile"] = reply
    result = await DropiMcpSession(oauth, settings).call_tool(
        "get_customer_fingerprint_profile", {"phone": "3000000000"}
    )
    assert result.data["risk_label"] == "Segura"
    assert refreshed == [True] and seen == ["old", "new"]


async def test_transport_error_becomes_dropi_mcp_error(fake, mcp_session):
    client, _ = fake
    client.replies["get_order"] = ConnectionError("boom")
    with pytest.raises(DropiMcpError):
        await mcp_session.call_tool("get_order", {})


# --- McpDropi -------------------------------------------------------------------------------


@pytest.fixture
def dropi(fake, mcp_session):
    client, _ = fake
    return McpDropi(mcp_session, Settings()), client


async def test_get_orders_with_carrier_lookup(dropi):
    api, client = dropi
    client.replies["get_order"] = GET_ORDER
    client.replies["list_orders"] = LIST_ORDERS.replace("88000002", "88000001")
    orders = await api.get_orders(["88000001"])
    assert len(orders) == 1
    order = orders[0]
    assert (order.dropi_id, order.status, order.tracking_code) == (
        "88000001",
        "NOVEDAD",
        "000000000001",
    )
    assert order.carrier == "ENVIA"
    assert client.calls[0] == ("get_order", {"id": "88000001"})


async def test_get_orders_skips_errors(dropi):
    api, client = dropi
    client.replies["get_order"] = "No se encontró el pedido"
    assert await api.get_orders(["1"]) == []
    client.replies["get_order"] = ConnectionError("x")
    assert await api.get_orders(["1"]) == []


async def test_wallet_balance_is_none(dropi):
    assert await dropi[0].wallet_balance() is None


async def test_fingerprint(dropi):
    api, client = dropi
    client.replies["get_customer_fingerprint_profile"] = FINGERPRINT
    fp = await api.fingerprint("+57 300 000 0301")
    assert (fp.delivery_probability, fp.return_probability, fp.risk_label) == (87, 12, "Segura")
    assert client.calls[0][1] == {"phone": "3000000301"}
    client.replies["get_customer_fingerprint_profile"] = "No se encontró huella para ese número"
    assert await api.fingerprint("3000000301") is None


async def test_quote_shipping(dropi):
    api, client = dropi
    client.replies["search_cities"] = CITIES
    client.replies["quote_shipping"] = QUOTE
    client.replies["list_carriers"] = "items[2]{id,name}:\n  3,ENVIA\n  5,TCC\ncount: 2"
    quotes = await api.quote_shipping(
        "Villavicencio", "Meta", [{"id": 2106565, "price": 99900, "quantity": 1}]
    )
    assert [(q.carrier, q.cost, q.carrier_id) for q in quotes] == [
        ("ENVIA", 19105.5, 3),
        ("TCC", 19825.4 + 1498.5, 5),
    ]
    sent = dict(client.calls)["quote_shipping"]
    assert sent == {
        "destination_city": {"id": 510, "dane_code": "50001000", "zip_code": None},
        "products": [{"id": 2106565, "type": "SIMPLE", "quantity": 1, "price": 99900}],
        "cash_on_delivery": True,
    }


async def test_quote_shipping_picks_city_by_department(dropi):
    api, client = dropi
    client.replies["search_cities"] = (
        "items[2]{id,department_id,name,cod_dane,zip_code}:\n"
        '  1,5,SAN JOSE,"11111111",""\n  2,7,SAN JOSE,"22222222",""\ncount: 2'
    )
    client.replies["list_departments"] = "items[2]{id,name}:\n  5,CALDAS\n  7,GUAVIARE\ncount: 2"
    client.replies["quote_shipping"] = QUOTE
    client.replies["list_carriers"] = "count: 0"
    await api.quote_shipping("San José", "Guaviare", [{"id": 1, "price": 1000, "quantity": 1}])
    assert dict(client.calls)["quote_shipping"]["destination_city"]["dane_code"] == "22222222"


async def test_quote_shipping_unknown_city(dropi):
    api, client = dropi
    client.replies["search_cities"] = "items[0]{id,department_id,name,cod_dane,zip_code}:\ncount: 0"
    assert await api.quote_shipping("Nada", "Nada", [{"id": 1, "price": 1, "quantity": 1}]) == []


def order_request(**over) -> DropiOrderRequest:
    base = dict(
        name="Ana",
        surname="Pérez",
        phone="3001112233",
        address="Calle 10 # 20-30",
        department="Cundinamarca",
        city="Fusagasugá",
        products=[{"id": 2106565, "price": 99900, "quantity": 1}],
        shop_order_id="1001",
        shop_order_number="#1001",
    )
    return DropiOrderRequest(**{**base, **over})


async def test_create_order(dropi):
    api, client = dropi
    client.replies["create_order"] = CREATED
    created = await api.create_order(order_request(carrier_id=3))
    assert (created.dropi_id, created.status) == ("88000003", "PENDIENTE")
    sent = client.calls[-1][1]  # search_cities fails in this fake: the old upper-casing remains
    assert sent["state"] == "CUNDINAMARCA" and sent["city"] == "FUSAGASUGA"
    assert sent["dir"] == "Calle 10 # 20-30" and sent["rate_type"] == "CON RECAUDO"
    assert sent["products"] == [{"id": 2106565, "price": 99900, "quantity": 1}]
    assert sent["surname"] == "Perez"  # plain ASCII: Dropi's core rejected accents
    assert "shop_order_number" not in sent  # it made Dropi reject orders the web accepted
    assert sent["distribution_company_id"] == 3
    assert sent["notes"] == "Pedido Shopify 1001 - TuyOS"


async def test_create_order_rejection_is_not_retried_with_another_carrier(dropi):
    """The carrier is the owner's rule (cheapest, or the office's): Dropi never picks it."""
    api, client = dropi
    client.replies["create_order"] = "Error: core rejected the request"
    with pytest.raises(DropiError) as info:
        await api.create_order(order_request(carrier_id=5))
    sent = [c[1] for c in client.calls if c[0] == "create_order"]
    assert len(sent) == 2 and all(s["distribution_company_id"] == 5 for s in sent)
    assert "core rejected" in str(info.value)


async def test_create_order_retries_a_rejection_with_the_basic_payload(dropi):
    """#1146: "core rejected" on the full payload; the second attempt goes through."""
    api, client = dropi
    replies = iter(["Error: core rejected the request", CREATED])
    client.replies["create_order"] = lambda args: next(replies)
    created = await api.create_order(order_request(
        name="Julián", surname="Martínez Toro", address="Manz 1 casa 1 urbanización San Fernando",
        products=[{"id": 2293984, "price": 89900, "quantity": 1, "variation_id": 2413856}],
        shop_order_number="#1146", carrier_id=2))
    assert created.dropi_id == "88000003"
    first, second = [c[1] for c in client.calls if c[0] == "create_order"]
    assert first["name"] == "Julian" and first["surname"] == "Martinez Toro"
    assert first["dir"] == "Manz 1 casa 1 urbanizacion San Fernando"
    assert first["products"] == [
        {"id": 2293984, "price": 89900, "quantity": 1, "variation_id": 2413856}]
    assert "notes" not in second and second["distribution_company_id"] == 2
    assert second["products"] == first["products"]


def test_plain_text_and_basic_address():
    assert dropi_mcp._plain_text("  Peñalosa   N°5 ") == "Penalosa N5"
    raw = dropi_mcp._plain_text("Cra 9 N°10A-97 (casa) apto: 2")
    assert dropi_mcp._address_basic(raw) == "Cra 9 N10A-97 casa apto 2"


async def test_create_order_failure(dropi):
    api, client = dropi
    client.replies["create_order"] = "Error: ciudad inválida"
    with pytest.raises(DropiError):
        await api.create_order(order_request())


async def test_create_order_sends_dropis_own_city_and_department(dropi):
    api, client = dropi
    client.replies["search_cities"] = (
        "items[1]{id,department_id,name,cod_dane,zip_code}:\n"
        '  900,25,FUSAGASUGA,"25290000",""\ncount: 1'
    )
    client.replies["list_departments"] = (
        "items[2]{id,name}:\n  25,CUNDINAMARCA\n  26,OTRO\ncount: 2"
    )
    client.replies["create_order"] = CREATED
    await api.create_order(order_request(department="Cundinamarca (Col.)"))
    sent = client.calls[-1][1]
    assert sent["city"] == "FUSAGASUGA" and sent["state"] == "CUNDINAMARCA"


async def test_create_order_falls_back_to_upper_when_city_lookup_fails(dropi):
    api, client = dropi
    client.replies["search_cities"] = RuntimeError("boom")
    client.replies["create_order"] = CREATED
    await api.create_order(order_request())
    sent = client.calls[-1][1]
    assert sent["city"] == "FUSAGASUGA" and sent["state"] == "CUNDINAMARCA"


async def test_find_orders_filters_by_phone(dropi):
    api, client = dropi
    two = LIST_ORDERS.replace("count: 1", "count: 2").replace("items[1]", "items[2]")
    other = (
        '  "1",ENTREGADO,Otra,"3000000000",BELLO,1,COP,"",TCC,CON RECAUDO,"2026-12-01T10:00:00"\n'
    )
    two = two.replace("count: 2", other + "count: 2")
    client.replies["list_orders"] = two
    found = await api.find_orders("+573000000302", "Rosa", days=10)
    assert [(o.dropi_id, o.status, o.carrier) for o in found] == [
        ("88000002", "PENDIENTE CONFIRMACION", "ENVIA")
    ]
    args = client.calls[0][1]
    assert args["text_to_search"] == "3000000302"
    assert set(args) == {"text_to_search", "from", "until"}
    assert args["from"] < args["until"]


async def test_find_orders_falls_back_to_name(dropi):
    api, client = dropi
    calls = []

    def reply(args):
        calls.append(args["text_to_search"])
        return LIST_ORDERS if args["text_to_search"] == "Rosa" else "count: 0"

    client.replies["list_orders"] = reply
    found = await api.find_orders("3000000302", "Rosa")
    assert calls == ["3000000302", "Rosa"] and len(found) == 1


# --- get_dropi selection --------------------------------------------------------------------


def test_get_dropi_selection(monkeypatch):
    class Stub:
        configured = False

    stub = Stub()
    monkeypatch.setattr(dropi_mcp, "_session", stub)
    monkeypatch.setattr(dropi_module, "_mcp", None)
    monkeypatch.setattr(dropi_module, "_http", None)
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "dropi_integration_key", "")
    assert isinstance(dropi_module.get_dropi(), NullDropi)

    monkeypatch.setattr(settings, "dropi_integration_key", "KEY")
    from app.services.dropi_http import HttpDropi

    assert isinstance(dropi_module.get_dropi(), HttpDropi)

    stub.configured = True
    assert isinstance(dropi_module.get_dropi(), McpDropi)


def test_text_wrapped_as_structured_result_is_parsed():
    from types import SimpleNamespace

    from app.services.dropi_mcp import _to_result

    text = "buyer_type: Frecuente\nrisk_label: Segura\ndelivery_probability: 87.88\nreturn_probability: 12.12"
    raw = SimpleNamespace(
        content=[SimpleNamespace(text=text)], structured_content={"result": text}, is_error=False
    )
    result = _to_result("get_customer_fingerprint_profile", raw, 5)
    assert result.data["risk_label"] == "Segura"
    assert result.data["delivery_probability"] == 87.88
