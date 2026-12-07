"""Typed Dropi errors: what the MCP session and McpDropi raise, and what safe_error hides."""

from contextlib import asynccontextmanager

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from app.config import Settings
from app.services import dropi_mcp
from app.services.dropi_errors import (
    DropiAuthError,
    DropiError,
    DropiRejected,
    DropiUnavailable,
    safe_error,
)
from app.services.dropi_mcp import DropiMcpError, DropiMcpSession, McpDropi
from app.services.mcp_oauth import McpOAuth
from tests.test_dropi_mcp import CITIES, order_request


class Client:
    def __init__(self, replies):
        self.replies = replies
        self.calls: list[str] = []

    async def call_tool(self, name, arguments):
        self.calls.append(name)
        reply = self.replies[name]
        if isinstance(reply, Exception):
            raise reply
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=reply)], is_error=name in self.errors
        )

    errors: tuple = ()


@pytest.fixture
def client():
    fake = Client({})
    fake.opened = 0

    @asynccontextmanager
    async def connector(url, token):
        fake.opened += 1
        yield fake

    dropi_mcp.set_connector(connector)
    yield fake
    dropi_mcp.set_connector(None)


@pytest.fixture
def session(session_factory, monkeypatch):
    monkeypatch.setattr(dropi_mcp, "_auth_alert_raised", False)
    settings = Settings(dropi_mcp_token="static-token", public_base_url="https://x.test")
    return DropiMcpSession(McpOAuth(settings, session_factory), settings)


# --- safe_error -------------------------------------------------------------------------


def test_safe_error_hides_phones_emails_and_tokens():
    assert safe_error("fallo con 3001235678 y 573001235678") == "fallo con •••5678 y •••5678"
    assert safe_error("escribe a ana.perez@correo.co ya") == "escribe a [email] ya"
    assert safe_error("Authorization: Bearer abc.def-123 fin") == "Authorization: [oculto] fin"
    assert safe_error("url?token=xyz&a=1") == "url?[oculto]"
    assert safe_error("access_token: secreto") == "[oculto]"
    assert safe_error("  muchos \n  espacios\t aquí ") == "muchos espacios aquí"
    assert safe_error("123456") == "123456"  # short numbers (ids, codes) stay readable


def test_safe_error_caps_the_length():
    out = safe_error("x" * 2000)
    assert len(out) == 500 and out.endswith("…")
    assert len(safe_error("y" * 300, 100)) == 100


def test_error_hierarchy():
    assert issubclass(DropiAuthError, DropiUnavailable) and issubclass(DropiUnavailable, DropiError)
    assert issubclass(DropiRejected, DropiError) and not issubclass(DropiRejected, DropiUnavailable)
    from app.services.dropi_http import DropiError as legacy

    assert legacy is DropiError


# --- the session ------------------------------------------------------------------------


async def test_jsonrpc_error_is_rejected_with_detail_and_not_retried(client, session):
    client.replies["create_order"] = MCPError(
        -32603, "core rejected the request", {"field": "city"}
    )
    with pytest.raises(DropiMcpError) as info:
        await session.call_tool("create_order", {})
    err = info.value
    assert err.kind == "rejected" and "core rejected the request" in str(err)
    assert "core rejected the request" in err.detail and "-32603" in err.detail
    assert '"field": "city"' in err.detail
    assert client.calls == ["create_order"] and client.opened == 1  # one single attempt


async def test_timeout_and_network_kinds(client, session):
    client.replies["get_order"] = TimeoutError()
    with pytest.raises(DropiMcpError) as info:
        await session.call_tool("get_order", {})
    assert info.value.kind == "timeout"
    client.replies["get_order"] = ConnectionError("boom 3001235678")
    with pytest.raises(DropiMcpError) as info:
        await session.call_tool("get_order", {})
    assert info.value.kind == "network" and "•••5678" in info.value.detail


async def test_401_is_auth_and_raises_the_alert(client, session, monkeypatch):
    raised = []

    async def fake_raise(key, message, **kw):
        raised.append((key, message))
        return True

    cleared = []

    async def fake_clear(key, **kw):
        cleared.append(key)

    monkeypatch.setattr(dropi_mcp.alerts, "raise_alert", fake_raise)
    monkeypatch.setattr(dropi_mcp.alerts, "clear_alert", fake_clear)
    client.replies["get_order"] = RuntimeError("Client error '401 Unauthorized' for url")
    with pytest.raises(DropiMcpError) as info:
        await session.call_tool("get_order", {})
    assert info.value.kind == "auth"
    assert raised and raised[0][0] == "dropi" and "401" in raised[0][1]
    assert dropi_mcp._auth_alert_raised is True and cleared == []
    # the next good call clears the alert once
    client.replies["get_order"] = "status: PENDIENTE"
    await session.call_tool("get_order", {})
    await session.call_tool("get_order", {})
    assert cleared == ["dropi"] and dropi_mcp._auth_alert_raised is False


async def test_not_connected_is_auth(session_factory, client, monkeypatch):
    monkeypatch.setattr(dropi_mcp, "_auth_alert_raised", False)

    async def quiet(*a, **kw):
        return True

    monkeypatch.setattr(dropi_mcp.alerts, "raise_alert", quiet)
    bare = DropiMcpSession(McpOAuth(Settings(), session_factory), Settings())
    with pytest.raises(DropiMcpError) as info:
        await bare.call_tool("get_order", {})
    assert info.value.kind == "auth"


# --- McpDropi mapping -------------------------------------------------------------------


@pytest.fixture
def api(client, session):
    return McpDropi(session, Settings()), client


async def test_mcp_errors_map_to_typed_dropi_errors(api):
    dropi, client = api
    client.replies["get_order"] = MCPError(-32000, "no", None)
    with pytest.raises(DropiRejected) as rejected:
        await dropi._call("get_order", {})
    assert "no (código -32000)" in rejected.value.detail
    client.replies["get_order"] = ConnectionError("down")
    with pytest.raises(DropiUnavailable) as unavailable:
        await dropi._call("get_order", {})
    assert not isinstance(unavailable.value, DropiAuthError)
    client.replies["get_order"] = RuntimeError("401 Unauthorized")
    with pytest.raises(DropiAuthError):
        await dropi._call("get_order", {})


async def test_create_order_error_keeps_the_long_detail(api):
    dropi, client = api
    client.replies["search_cities"] = RuntimeError("no")
    client.replies["create_order"] = "Error: " + "ciudad inválida " * 25  # ~400 chars
    client.errors = ("create_order",)
    with pytest.raises(DropiRejected) as info:
        await dropi.create_order(order_request())
    assert 200 < len(info.value.detail) <= 500
    assert str(info.value).startswith("Dropi no creó el pedido: ")
    assert len(str(info.value)) <= len("Dropi no creó el pedido: ") + 120


async def test_quote_errors_are_rejected_not_empty(api):
    dropi, client = api
    products = [{"id": 1, "price": 1000, "quantity": 1}]
    client.replies["search_cities"] = "Error: servicio caído"
    client.errors = ("search_cities",)
    with pytest.raises(DropiRejected, match="search_cities"):
        await dropi.quote_shipping("Cali", "Valle", products)
    client.errors = ("quote_shipping",)
    client.replies["search_cities"] = CITIES
    client.replies["quote_shipping"] = "Error: ciudad sin DANE"
    with pytest.raises(DropiRejected, match="quote_shipping") as info:
        await dropi.quote_shipping("Villavicencio", "Meta", products)
    assert "ciudad sin DANE" in info.value.detail
    client.errors = ()
    client.replies["quote_shipping"] = "mensaje sin tabla"  # no carriers key at all
    with pytest.raises(DropiRejected):
        await dropi.quote_shipping("Villavicencio", "Meta", products)


async def test_all_carriers_with_error_means_no_coverage(api):
    dropi, client = api
    client.replies["search_cities"] = CITIES
    client.replies["list_carriers"] = "count: 0"
    client.replies["quote_shipping"] = (
        "carriers[1]{carrier,service,shipping_cost,insurance,trajectory,error}:\n"
        "  VELOCES,normal,null,null,\"\",No disponible\ncount: 1"
    )
    products = [{"id": 1, "price": 1000, "quantity": 1}]
    assert await dropi.quote_shipping("Villavicencio", "Meta", products) == []


async def test_fingerprint_failure_raises_but_no_history_is_none(api):
    dropi, client = api
    client.replies["get_customer_fingerprint_profile"] = ConnectionError("down")
    with pytest.raises(DropiUnavailable):
        await dropi.fingerprint("3001234567")
    client.replies["get_customer_fingerprint_profile"] = "No se encontró huella para este número"
    assert await dropi.fingerprint("3001234567") is None
