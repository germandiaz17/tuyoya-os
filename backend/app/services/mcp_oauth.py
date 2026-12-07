"""OAuth 2.1 (PKCE S256) client for a remote MCP server: discovery, dynamic client registration,
authorization-code exchange and token refresh. Used for Dropi's MCP (https://mcp.dropi.co/mcp).

Why: Dropi's MCP is reached with the owner's own login, so TuyOS needs no stored password.
Invariants:
- Everything lives in one row of the `settings` table (key `dropi_mcp_auth`, JSON).
- Tokens are never logged; the pending login attempt expires (PENDING_TTL) and is single use.
- A login Dropi refuses to renew is dropped and raises the "dropi" panel alert.
- The HTTP transport is injectable (`set_transport`) so tests never touch the network.
On failure: McpOAuthError with a message safe to show in the panel.
Tests: tests/test_integrations.py, tests/test_dropi_alerts.py
"""

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import Setting
from app.services.alerts import clear_alert, raise_alert

log = logging.getLogger(__name__)

SETTING_KEY = "dropi_mcp_auth"
PENDING_TTL = 15 * 60  # seconds an authorization attempt stays valid
REFRESH_MARGIN = 10 * 60  # renew the access token when fewer seconds than this are left
TRANSIENT_STATUSES = {408, 425, 429, 500, 502, 503, 504}  # Dropi hiccup: keep the login
CALLBACK_PATH = "/api/integrations/dropi/callback"

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_transport: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Tests inject an httpx.MockTransport here."""
    global _transport
    _transport = transport


class McpOAuthError(RuntimeError):
    """A message safe to show to the user (Spanish, no secrets)."""


@dataclass(slots=True)
class Discovery:
    resource: str
    authorization_server: str
    metadata: dict[str, Any]
    resource_metadata: dict[str, Any] | None = None
    scopes: list[str] = field(default_factory=list)

    @property
    def can_register(self) -> bool:
        return bool(self.metadata.get("registration_endpoint"))


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).isoformat() if epoch else None


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict):
            return str(body.get("error_description") or body.get("error") or "")[:200]
    except ValueError:
        pass
    return response.text[:120]


@asynccontextmanager
async def default_session_factory():
    from app.db import SessionLocal

    async with SessionLocal() as session:
        yield session


def fixed_session(session: AsyncSession) -> SessionFactory:
    """A factory that always yields an already-open session (the API's request session)."""

    @asynccontextmanager
    async def factory():
        yield session

    return factory


async def _tokens_in_fresh_engine() -> bool:
    """Is there a stored login? Uses its own engine so it can run in a helper thread."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            row = await session.get(Setting, SETTING_KEY)
            return bool(row and (row.value or {}).get("tokens"))
    finally:
        await engine.dispose()


class McpOAuth:
    def __init__(
        self,
        settings: Settings | None = None,
        session_factory: SessionFactory | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._factory = session_factory
        self._default_store = session_factory is None
        self._clock = clock
        self._lock = asyncio.Lock()
        self._known: bool | None = None  # cached "has stored tokens"
        self._known_at = 0.0

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    @property
    def mcp_url(self) -> str:
        return self.settings.dropi_mcp_url

    @property
    def redirect_uri(self) -> str:
        base = self.settings.public_url
        if not base:
            raise McpOAuthError(
                "Falta la URL pública del panel: define PUBLIC_BASE_URL (o NGROK_DOMAIN) en el .env"
            )
        return base + CALLBACK_PATH

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=_transport, timeout=20, follow_redirects=False)

    # --- storage -----------------------------------------------------------------------

    def _session(self) -> AbstractAsyncContextManager[AsyncSession]:
        return (self._factory or default_session_factory)()

    async def load(self) -> dict[str, Any]:
        async with self._session() as session:
            row = await session.get(Setting, SETTING_KEY)
            state = dict(row.value) if row and row.value else {}
        self._remember(state)
        return state

    async def save(self, state: dict[str, Any]) -> None:
        async with self._session() as session:
            row = await session.get(Setting, SETTING_KEY)
            if row is None:
                session.add(Setting(key=SETTING_KEY, value=state))
            else:
                row.value = state
            await session.commit()
        self._remember(state)

    def _remember(self, state: dict[str, Any]) -> None:
        self._known = bool(state.get("tokens"))
        self._known_at = self._clock()

    def connected_sync(self) -> bool:
        """Synchronous 'is a login stored?' for `configured` checks. Cached for 30 s."""
        if not self._default_store:  # bound to a request session: only what it has loaded
            return bool(self._known)
        if self._known is not None and self._clock() - self._known_at < 30:
            return self._known
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                found = pool.submit(lambda: asyncio.run(_tokens_in_fresh_engine())).result(5)
        except Exception as exc:  # database unreachable: keep the last known answer
            log.warning("dropi mcp: could not read stored login: %s", type(exc).__name__)
            return bool(self._known)
        self._known, self._known_at = found, self._clock()
        return found

    # --- discovery ---------------------------------------------------------------------

    async def _get_json(self, client: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
        try:
            response = await client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def discover(self) -> Discovery:
        """Find the authorization server of the MCP URL (protected-resource metadata, then the 401
        challenge) and read its metadata.

        Raises: McpOAuthError when no OAuth metadata exists (use DROPI_MCP_TOKEN instead).
        """
        mcp_url = self.mcp_url
        origin = _origin(mcp_url)
        path = urlparse(mcp_url).path.rstrip("/")
        async with self._http() as client:
            resource_meta: dict[str, Any] | None = None
            candidates = []
            if path:
                candidates.append(f"{origin}/.well-known/oauth-protected-resource{path}")
            candidates.append(f"{origin}/.well-known/oauth-protected-resource")
            for url in candidates:
                resource_meta = await self._get_json(client, url)
                if resource_meta:
                    break
            if not resource_meta:  # the 401 of the MCP endpoint may point to the metadata
                resource_meta = await self._metadata_from_challenge(client, mcp_url)

            servers = (resource_meta or {}).get("authorization_servers") or []
            issuer = str(servers[0]).rstrip("/") if servers else origin
            metadata = await self._as_metadata(client, issuer)
        if not metadata:
            raise McpOAuthError(
                "No pude descubrir cómo iniciar sesión en Dropi (sin metadatos OAuth). "
                "Usa DROPI_MCP_TOKEN."
            )
        scopes = (resource_meta or {}).get("scopes_supported") or metadata.get("scopes_supported")
        return Discovery(
            resource=str((resource_meta or {}).get("resource") or mcp_url),
            authorization_server=issuer,
            metadata=metadata,
            resource_metadata=resource_meta,
            scopes=[str(s) for s in scopes] if isinstance(scopes, list) else [],
        )

    async def _metadata_from_challenge(
        self, client: httpx.AsyncClient, mcp_url: str
    ) -> dict[str, Any] | None:
        try:
            response = await client.get(mcp_url, headers={"Accept": "text/event-stream"})
        except httpx.HTTPError:
            return None
        header = response.headers.get("www-authenticate", "")
        match = re.search(r'resource_metadata="?([^",\s]+)"?', header)
        return await self._get_json(client, match.group(1)) if match else None

    async def _as_metadata(self, client: httpx.AsyncClient, issuer: str) -> dict[str, Any] | None:
        origin, path = _origin(issuer), urlparse(issuer).path.rstrip("/")
        urls = []
        if path:  # RFC 8414: the well-known segment goes between host and path
            urls.append(f"{origin}/.well-known/oauth-authorization-server{path}")
            urls.append(f"{origin}/.well-known/openid-configuration{path}")
            urls.append(f"{issuer}/.well-known/openid-configuration")
        urls.append(f"{origin}/.well-known/oauth-authorization-server")
        urls.append(f"{origin}/.well-known/openid-configuration")
        for url in urls:
            body = await self._get_json(client, url)
            if body and body.get("authorization_endpoint") and body.get("token_endpoint"):
                return body
        return None

    # --- registration + start ----------------------------------------------------------

    async def _register(self, discovery: Discovery, state: dict[str, Any]) -> str:
        """Return the client_id for this redirect URI, registering TuyOS dynamically if needed.

        A stored registration is reused while redirect URI and issuer are unchanged.
        Raises: McpOAuthError when the server has no registration endpoint or refuses it.
        """
        redirect_uri = self.redirect_uri
        client = state.get("client") or {}
        if (
            client.get("client_id")
            and client.get("redirect_uri") == redirect_uri
            and client.get("issuer") == discovery.authorization_server
        ):
            return str(client["client_id"])
        endpoint = discovery.metadata.get("registration_endpoint")
        if not endpoint:
            raise McpOAuthError(
                "Dropi no permite registrar clientes automáticamente; usa DROPI_MCP_TOKEN"
            )
        body = {
            "client_name": "TuyOS",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        if discovery.scopes:
            body["scope"] = " ".join(discovery.scopes)
        async with self._http() as http:
            try:
                response = await http.post(str(endpoint), json=body)
            except httpx.HTTPError as exc:
                raise McpOAuthError(f"No pude registrar TuyOS en Dropi: {exc}") from exc
        if response.status_code >= 400:
            raise McpOAuthError(
                f"Dropi rechazó el registro del cliente ({response.status_code}): "
                f"{_error_text(response)}"
            )
        client_id = (response.json() or {}).get("client_id")
        if not client_id:
            raise McpOAuthError("Dropi no devolvió client_id al registrar el cliente")
        state["client"] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "issuer": discovery.authorization_server,
        }
        return str(client_id)

    async def start(self) -> str:
        """Authorize URL the user must open to log in to Dropi."""
        discovery = await self.discover()
        state = await self.load()
        client_id = await self._register(discovery, state)
        now = self._clock()
        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        nonce = secrets.token_urlsafe(24)
        redirect_uri = self.redirect_uri
        pending = {
            k: v
            for k, v in (state.get("pending") or {}).items()
            if now - v["created_at"] < PENDING_TTL
        }
        pending[nonce] = {"verifier": verifier, "redirect_uri": redirect_uri, "created_at": now}
        state["pending"] = pending
        state["metadata"] = {
            "authorization_endpoint": discovery.metadata["authorization_endpoint"],
            "token_endpoint": discovery.metadata["token_endpoint"],
            "resource": self.mcp_url,
        }
        await self.save(state)
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": nonce,
            "resource": self.mcp_url,
        }
        if discovery.scopes:
            query["scope"] = " ".join(discovery.scopes)
        endpoint = str(discovery.metadata["authorization_endpoint"])
        sep = "&" if "?" in endpoint else "?"
        return f"{endpoint}{sep}{urlencode(query)}"

    # --- tokens ------------------------------------------------------------------------

    async def _token_request(self, data: dict[str, str], state: dict[str, Any]) -> dict[str, Any]:
        """POST to the token endpoint and return the JSON body with an access_token.

        Raises: McpOAuthError; `status` is set when Dropi answered with an HTTP error (the login is
        dead) and absent on network trouble (the tokens are kept).
        """
        endpoint = (state.get("metadata") or {}).get("token_endpoint")
        if not endpoint:
            raise McpOAuthError("Falta iniciar la conexión con Dropi")
        async with self._http() as http:
            try:
                response = await http.post(
                    str(endpoint), data=data, headers={"Accept": "application/json"}
                )
            except httpx.HTTPError as exc:
                raise McpOAuthError(f"No pude contactar a Dropi: {exc}") from exc
        if response.status_code >= 400:
            err = McpOAuthError(
                f"Dropi rechazó el inicio de sesión ({response.status_code}): "
                f"{_error_text(response)}"
            )
            err.status = response.status_code  # type: ignore[attr-defined]
            raise err
        try:
            body = response.json()
        except ValueError as exc:
            raise McpOAuthError("Dropi respondió algo que no entiendo al pedir el token") from exc
        if not isinstance(body, dict) or not body.get("access_token"):
            raise McpOAuthError("Dropi no devolvió un access_token")
        return body

    def _store_tokens(self, state: dict[str, Any], body: dict[str, Any]) -> None:
        old = state.get("tokens") or {}
        expires_in = body.get("expires_in")
        try:
            expires_at = self._clock() + float(expires_in) if expires_in else None
        except (TypeError, ValueError):
            expires_at = None
        state["tokens"] = {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or old.get("refresh_token"),
            "expires_at": expires_at,
            "token_type": body.get("token_type") or "Bearer",
        }
        state["last_error"] = None

    async def finish(self, code: str, nonce: str) -> None:
        """Exchange the authorization code for tokens (PKCE verifier from the pending attempt).

        Raises: McpOAuthError for an unknown or expired `nonce`, a missing code or a refused
        exchange.
        Clears the "dropi" alert on success.
        """
        async with self._lock:
            state = await self.load()
            pending = dict(state.get("pending") or {})
            attempt = pending.pop(nonce, None) if nonce else None
            if attempt is None or self._clock() - attempt["created_at"] >= PENDING_TTL:
                state["pending"] = pending
                await self.save(state)
                raise McpOAuthError(
                    "El enlace de conexión venció o no es válido. Inténtalo de nuevo."
                )
            if not code:
                raise McpOAuthError("Dropi no devolvió el código de autorización")
            try:
                body = await self._token_request(
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": attempt["redirect_uri"],
                        "client_id": (state.get("client") or {}).get("client_id", ""),
                        "code_verifier": attempt["verifier"],
                        "resource": self.mcp_url,
                    },
                    state,
                )
            except McpOAuthError as exc:
                state["pending"] = pending
                state["last_error"] = str(exc)
                await self.save(state)
                raise
            state["pending"] = pending
            self._store_tokens(state, body)
            await self.save(state)
        await clear_alert("dropi", session_factory=self._factory)

    async def refresh(self, force: bool = False) -> None:
        """Renew the access token when it is about to expire (or when `force`)."""
        async with self._lock:
            state = await self.load()
            tokens = state.get("tokens")
            if not tokens:
                raise McpOAuthError("Dropi no está conectado")
            expires_at = tokens.get("expires_at")
            if not force and (not expires_at or expires_at - self._clock() > REFRESH_MARGIN):
                return
            if not tokens.get("refresh_token"):
                await self._disconnect_with_error(
                    state, "La sesión de Dropi venció; vuelve a conectar"
                )
                raise McpOAuthError(state["last_error"])
            try:
                body = await self._token_request(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": tokens["refresh_token"],
                        "client_id": (state.get("client") or {}).get("client_id", ""),
                        "resource": self.mcp_url,
                    },
                    state,
                )
            except McpOAuthError as exc:
                status = getattr(exc, "status", 0)
                if status and status not in TRANSIENT_STATUSES:
                    # Another process (API vs worker) may have rotated the refresh token just
                    # before us: if the stored one changed, the login is alive, so use it.
                    fresh = await self.load()
                    fresh_tokens = fresh.get("tokens") or {}
                    if fresh_tokens.get("refresh_token") not in (None, tokens["refresh_token"]):
                        return
                    await self._disconnect_with_error(
                        state, f"No se pudo renovar la sesión de Dropi; vuelve a conectar. {exc}"
                    )
                else:  # network trouble or Dropi overloaded: keep the tokens, try again later
                    state["last_error"] = str(exc)
                    await self.save(state)
                raise McpOAuthError(state["last_error"]) from exc
            self._store_tokens(state, body)
            await self.save(state)

    async def _disconnect_with_error(self, state: dict[str, Any], message: str) -> None:
        """Drop the tokens, remember `message` and raise the "dropi" alert."""
        state["tokens"] = None
        state["last_error"] = message
        await self.save(state)
        await raise_alert("dropi", message, session_factory=self._factory, settings=self._settings)

    async def access_token(self) -> str | None:
        """A valid access token, or None when not connected."""
        state = await self.load()
        tokens = state.get("tokens")
        if not tokens:
            return None
        expires_at = tokens.get("expires_at")
        if expires_at and expires_at - self._clock() <= REFRESH_MARGIN:
            await self.refresh()
            state = await self.load()
            tokens = state.get("tokens")
            if not tokens:
                return None
        return str(tokens["access_token"])

    async def disconnect(self) -> None:
        """Forget tokens, pending attempts and tools and clear the alert.

        The client registration is kept, so reconnecting does not register again.
        """
        state = await self.load()
        for key in ("tokens", "pending", "last_error", "tools"):
            state.pop(key, None)
        await self.save(state)
        await clear_alert("dropi", session_factory=self._factory)

    async def status(self) -> dict[str, Any]:
        """What the panel shows: connected, token expiry, last error and known tool names."""
        state = await self.load()
        tokens = state.get("tokens") or {}
        return {
            "connected": bool(tokens),
            "expires_at": _iso(tokens.get("expires_at")),
            "last_error": state.get("last_error"),
            "tools": state.get("tools"),
        }

    async def set_tools(self, names: list[str] | None, error: str | None = None) -> None:
        state = await self.load()
        if names is not None:
            state["tools"] = names
        state["last_error"] = error
        await self.save(state)
