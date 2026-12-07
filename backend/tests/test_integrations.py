import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.config import Settings, get_settings
from app.main import app
from app.services import mcp_oauth
from app.services.mcp_oauth import McpOAuth, McpOAuthError

BASE = "https://tuyos.test"
REDIRECT = f"{BASE}/api/integrations/dropi/callback"


class FakeDropiAuth:
    """Dropi's authorization server, as httpx.MockTransport."""

    def __init__(self, *, register=True, protected_resource=True):
        self.register = register
        self.protected_resource = protected_resource
        self.requests: list[httpx.Request] = []
        self.token_calls: list[dict[str, str]] = []
        self.refresh_ok = True
        self.expires_in = 3600

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(404)
        if path == "/.well-known/oauth-protected-resource" and self.protected_resource:
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.dropi.co/mcp",
                    "authorization_servers": ["https://mcp.dropi.co"],
                    "scopes_supported": ["orders", "offline_access"],
                },
            )
        if path == "/.well-known/oauth-authorization-server":
            meta = {
                "issuer": "https://mcp.dropi.co",
                "authorization_endpoint": "https://mcp.dropi.co/authorize",
                "token_endpoint": "https://mcp.dropi.co/token",
            }
            if self.register:
                meta["registration_endpoint"] = "https://mcp.dropi.co/register"
            return httpx.Response(200, json=meta)
        if path == "/register":
            body = json.loads(request.content)
            assert body["redirect_uris"] == [REDIRECT]
            assert body["token_endpoint_auth_method"] == "none"
            assert body["client_name"] == "TuyOS"
            assert body["grant_types"] == ["authorization_code", "refresh_token"]
            return httpx.Response(201, json={"client_id": "client-123"})
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_calls.append(form)
            if form["grant_type"] == "refresh_token" and not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            n = len(self.token_calls)
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{n}",
                    "refresh_token": f"refresh-{n}",
                    "expires_in": self.expires_in,
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(404)


@pytest.fixture
def dropi_auth():
    fake = FakeDropiAuth()
    mcp_oauth.set_transport(httpx.MockTransport(fake))
    yield fake
    mcp_oauth.set_transport(None)


@pytest.fixture(autouse=True)
def public_url():
    settings = get_settings()
    original = (settings.public_base_url, settings.dropi_mcp_token)
    settings.public_base_url, settings.dropi_mcp_token = BASE, ""
    app.dependency_overrides[get_settings] = lambda: settings
    yield
    settings.public_base_url, settings.dropi_mcp_token = original
    app.dependency_overrides.pop(get_settings, None)


def make_oauth(session_factory, clock=None) -> McpOAuth:
    kwargs = {"clock": clock} if clock else {}
    return McpOAuth(Settings(public_base_url=BASE), session_factory, **kwargs)


# --- OAuth client -----------------------------------------------------------------------------


async def test_discovery_registration_and_authorize_url(dropi_auth, session_factory):
    oauth = make_oauth(session_factory)
    url = await oauth.start()
    parsed = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://mcp.dropi.co/authorize"
    assert q["response_type"] == "code" and q["client_id"] == "client-123"
    assert q["redirect_uri"] == REDIRECT and q["code_challenge_method"] == "S256"
    assert q["resource"] == "https://mcp.dropi.co/mcp"
    assert q["scope"] == "orders offline_access"
    assert len(q["code_challenge"]) == 43 and q["state"]
    state = await oauth.load()
    assert state["client"]["client_id"] == "client-123"
    assert q["state"] in state["pending"]


async def test_registration_is_reused(dropi_auth, session_factory):
    oauth = make_oauth(session_factory)
    await oauth.start()
    await oauth.start()
    assert [r.url.path for r in dropi_auth.requests].count("/register") == 1


async def test_no_registration_endpoint(session_factory):
    mcp_oauth.set_transport(httpx.MockTransport(FakeDropiAuth(register=False)))
    try:
        with pytest.raises(McpOAuthError, match="DROPI_MCP_TOKEN"):
            await make_oauth(session_factory).start()
    finally:
        mcp_oauth.set_transport(None)


async def test_authorization_server_defaults_to_origin(session_factory):
    mcp_oauth.set_transport(httpx.MockTransport(FakeDropiAuth(protected_resource=False)))
    try:
        found = await make_oauth(session_factory).discover()
        assert found.authorization_server == "https://mcp.dropi.co"
        assert found.can_register
    finally:
        mcp_oauth.set_transport(None)


async def test_discovery_via_www_authenticate(session_factory):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/mcp":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.dropi.co/meta/pr"'
                },
            )
        if path == "/meta/pr":
            return httpx.Response(200, json={"authorization_servers": ["https://auth.dropi.co"]})
        if path == "/.well-known/oauth-authorization-server":
            assert request.url.host == "auth.dropi.co"
            return httpx.Response(
                200,
                json={"authorization_endpoint": "https://auth.dropi.co/a", "token_endpoint": "t"},
            )
        return httpx.Response(404)

    mcp_oauth.set_transport(httpx.MockTransport(handler))
    try:
        found = await make_oauth(session_factory).discover()
        assert found.authorization_server == "https://auth.dropi.co"
    finally:
        mcp_oauth.set_transport(None)


async def test_openid_configuration_fallback(session_factory):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={"authorization_endpoint": "https://mcp.dropi.co/a", "token_endpoint": "t"},
            )
        return httpx.Response(404)

    mcp_oauth.set_transport(httpx.MockTransport(handler))
    try:
        assert (await make_oauth(session_factory).discover()).metadata["token_endpoint"] == "t"
    finally:
        mcp_oauth.set_transport(None)


async def test_finish_exchanges_code_and_stores_tokens(dropi_auth, session_factory):
    now = [1000.0]
    oauth = make_oauth(session_factory, clock=lambda: now[0])
    url = await oauth.start()
    nonce = parse_qs(urlparse(url).query)["state"][0]
    await oauth.finish("the-code", nonce)
    form = dropi_auth.token_calls[0]
    assert form["grant_type"] == "authorization_code" and form["code"] == "the-code"
    assert form["client_id"] == "client-123" and form["redirect_uri"] == REDIRECT
    assert form["resource"] == "https://mcp.dropi.co/mcp" and len(form["code_verifier"]) >= 43
    assert await oauth.access_token() == "access-1"
    assert (await oauth.status())["connected"] is True
    with pytest.raises(McpOAuthError):  # the state is single use
        await oauth.finish("the-code", nonce)


async def test_finish_rejects_bad_and_expired_state(dropi_auth, session_factory):
    now = [1000.0]
    oauth = make_oauth(session_factory, clock=lambda: now[0])
    with pytest.raises(McpOAuthError):
        await oauth.finish("c", "nope")
    nonce = parse_qs(urlparse(await oauth.start()).query)["state"][0]
    now[0] += 16 * 60
    with pytest.raises(McpOAuthError):
        await oauth.finish("c", nonce)
    assert dropi_auth.token_calls == []


async def test_token_refresh_near_expiry(dropi_auth, session_factory):
    now = [1000.0]
    oauth = make_oauth(session_factory, clock=lambda: now[0])
    nonce = parse_qs(urlparse(await oauth.start()).query)["state"][0]
    await oauth.finish("c", nonce)
    now[0] += 2000
    assert await oauth.access_token() == "access-1"  # still valid, no refresh
    now[0] += 1000  # 600 s left: inside the 10-minute renewal margin
    assert await oauth.access_token() == "access-2"
    form = dropi_auth.token_calls[-1]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "refresh-1"
    assert (await oauth.load())["tokens"]["refresh_token"] == "refresh-2"


async def test_failed_refresh_marks_disconnected(dropi_auth, session_factory):
    now = [1000.0]
    oauth = make_oauth(session_factory, clock=lambda: now[0])
    nonce = parse_qs(urlparse(await oauth.start()).query)["state"][0]
    await oauth.finish("c", nonce)
    dropi_auth.refresh_ok = False
    now[0] += 3590
    with pytest.raises(McpOAuthError):
        await oauth.access_token()
    status = await oauth.status()
    assert status["connected"] is False and "invalid_grant" in status["last_error"]
    assert await oauth.access_token() is None


# --- API --------------------------------------------------------------------------------------


async def test_integrations_require_auth(client):
    assert (await client.get("/api/integrations")).status_code == 401
    for path in ("connect", "disconnect", "test"):
        assert (await client.post(f"/api/integrations/dropi/{path}")).status_code == 401


async def test_list_integrations(client, auth):
    response = await client.get("/api/integrations", headers=auth)
    assert response.status_code == 200
    items = {i["key"]: i for i in response.json()}
    assert list(items) == ["dropi", "whatsapp", "shopify", "claude"]
    assert items["dropi"]["kind"] == "mcp" and items["dropi"]["connected"] is False
    assert items["dropi"]["url"] == "https://mcp.dropi.co/mcp"
    assert items["whatsapp"]["kind"] == "api"
    assert set(items["dropi"]) == {
        "key", "name", "kind", "connected", "detail", "mode", "url", "expires_at",
        "last_error", "tools",
    }  # fmt: skip


async def test_static_token_mode(client, auth):
    get_settings().dropi_mcp_token = "tok"
    dropi = (await client.get("/api/integrations", headers=auth)).json()[0]
    assert dropi["connected"] is True and dropi["mode"] == "token"


async def test_connect_callback_flow(client, auth, dropi_auth):
    response = await client.post("/api/integrations/dropi/connect", headers=auth)
    assert response.status_code == 200
    url = response.json()["authorize_url"]
    nonce = parse_qs(urlparse(url).query)["state"][0]

    callback = await client.get(
        "/api/integrations/dropi/callback", params={"code": "abc", "state": nonce}
    )  # no auth header
    assert callback.status_code == 302
    assert callback.headers["location"] == f"{BASE}/integraciones?dropi=ok"

    dropi = (await client.get("/api/integrations", headers=auth)).json()[0]
    assert dropi["connected"] and dropi["mode"] == "oauth" and dropi["expires_at"]

    assert (await client.post("/api/integrations/dropi/disconnect", headers=auth)).json() == {
        "ok": True
    }
    assert (await client.get("/api/integrations", headers=auth)).json()[0]["connected"] is False


async def test_callback_state_mismatch(client, dropi_auth):
    response = await client.get(
        "/api/integrations/dropi/callback", params={"code": "abc", "state": "wrong"}
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{BASE}/integraciones?dropi=error&reason=")
    assert dropi_auth.token_calls == []


async def test_callback_provider_error(client):
    response = await client.get(
        "/api/integrations/dropi/callback", params={"error": "access_denied", "state": "x"}
    )
    assert "dropi=error&reason=access_denied" in response.headers["location"]


async def test_connect_without_registration(client, auth):
    mcp_oauth.set_transport(httpx.MockTransport(FakeDropiAuth(register=False)))
    try:
        response = await client.post("/api/integrations/dropi/connect", headers=auth)
    finally:
        mcp_oauth.set_transport(None)
    assert response.status_code == 400 and "DROPI_MCP_TOKEN" in response.json()["detail"]


async def test_test_endpoint(client, auth, dropi_auth):
    from contextlib import asynccontextmanager

    from app.services import dropi_mcp
    from tests.test_dropi_mcp import FakeClient

    get_settings().dropi_mcp_token = "tok"

    @asynccontextmanager
    async def connector(url, token):
        yield FakeClient({})

    dropi_mcp.set_connector(connector)
    try:
        body = (await client.post("/api/integrations/dropi/test", headers=auth)).json()
        assert body["ok"] is True and body["error"] is None
        assert [t["name"] for t in body["tools"]] == ["get_order", "list_orders"]
        dropi = (await client.get("/api/integrations", headers=auth)).json()[0]
        assert dropi["tools"] == ["get_order", "list_orders"]
    finally:
        dropi_mcp.set_connector(None)


async def test_test_endpoint_failure(client, auth):
    body = (await client.post("/api/integrations/dropi/test", headers=auth)).json()
    assert body["ok"] is False and body["tools"] == [] and body["error"]


def test_public_url_from_ngrok_domain():
    assert Settings(ngrok_domain="foo.ngrok-free.app").public_url == "https://foo.ngrok-free.app"
    assert Settings(public_base_url="https://a.b/", ngrok_domain="x").public_url == "https://a.b"
    assert Settings().public_url == ""


async def test_alerts_endpoint(client, auth, session_factory, dropi_auth, monkeypatch):
    from app.services import push

    async def no_push(*a, **kw):
        return 0

    monkeypatch.setattr(push, "send_push", no_push)
    assert (await client.get("/api/integrations/alerts")).status_code == 401
    assert (await client.get("/api/integrations/alerts", headers=auth)).json() == []

    from app.services.alerts import raise_alert

    await raise_alert("dropi", "La sesión de Dropi venció", session_factory=session_factory)
    body = (await client.get("/api/integrations/alerts", headers=auth)).json()
    assert len(body) == 1
    assert body[0]["key"] == "dropi" and body[0]["level"] == "error"
    assert body[0]["message"] == "La sesión de Dropi venció"
    assert body[0]["action_url"] == "/integraciones"

    # connecting again (finish) clears it
    url = (await client.post("/api/integrations/dropi/connect", headers=auth)).json()
    nonce = parse_qs(urlparse(url["authorize_url"]).query)["state"][0]
    await client.get("/api/integrations/dropi/callback", params={"code": "abc", "state": nonce})
    assert (await client.get("/api/integrations/alerts", headers=auth)).json() == []


async def test_dropi_test_ok_clears_the_alert(client, auth, session_factory, monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import dropi_mcp, push
    from app.services.alerts import raise_alert
    from tests.test_dropi_mcp import FakeClient

    async def no_push(*a, **kw):
        return 0

    monkeypatch.setattr(push, "send_push", no_push)
    get_settings().dropi_mcp_token = "tok"
    await raise_alert("dropi", "caída", session_factory=session_factory)

    @asynccontextmanager
    async def connector(url, token):
        yield FakeClient({})

    dropi_mcp.set_connector(connector)
    try:
        assert (await client.post("/api/integrations/dropi/test", headers=auth)).json()["ok"]
    finally:
        dropi_mcp.set_connector(None)
    assert (await client.get("/api/integrations/alerts", headers=auth)).json() == []


async def test_alerts_empty_in_demo_without_real_mcp(client, auth, session_factory, monkeypatch):
    from app.services.alerts import raise_alert

    async def no_push(*a, **kw):
        return 0

    from app.services import push

    monkeypatch.setattr(push, "send_push", no_push)
    await raise_alert("dropi", "caída", session_factory=session_factory)
    settings = get_settings()
    original = settings.demo_mode
    settings.demo_mode = True
    try:
        assert (await client.get("/api/integrations/alerts", headers=auth)).json() == []
    finally:
        settings.demo_mode = original
