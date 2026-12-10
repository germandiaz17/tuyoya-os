"""Integrations panel: what is connected, and the Dropi MCP OAuth login (connect / callback /
disconnect / test). Everything needs the panel login except the OAuth callback, which Dropi's
authorization server redirects the browser to."""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_auth
from app.config import Settings, get_settings
from app.db import get_session
from app.services.alerts import clear_alert, list_alerts
from app.services.dropi_mcp import DropiMcpSession
from app.services.health import check_integrations
from app.services.mcp_oauth import McpOAuth, McpOAuthError, fixed_session

router = APIRouter(prefix="/api/integrations", tags=["integrations"])


def get_oauth(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> McpOAuth:
    return McpOAuth(settings, fixed_session(session))


def _entry(key: str, name: str, kind: str, connected: bool, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "key": key,
        "name": name,
        "kind": kind,
        "connected": connected,
        "detail": None,
        "mode": None,
        "url": None,
        "expires_at": None,
        "last_error": None,
        "tools": None,
    }
    entry.update(extra)
    return entry


@router.get(
    "",
    dependencies=[Depends(require_auth)],
    summary="List integrations",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def list_integrations(
    oauth: McpOAuth = Depends(get_oauth), settings: Settings = Depends(get_settings)
) -> list[dict[str, Any]]:
    """Connection state of Dropi, WhatsApp, Shopify and Claude.

    In demo mode it also flags which ones are simulated.
    """
    status = await oauth.status()
    if status["connected"]:
        mode = "oauth"
    elif settings.dropi_mcp_token:
        mode = "token"
    else:
        mode = None
    dropi = _entry(
        "dropi",
        "Dropi",
        "mcp",
        mode is not None,
        mode=mode,
        url=settings.dropi_mcp_url,
        expires_at=status["expires_at"],
        last_error=status["last_error"],
        tools=status["tools"],
        detail={
            "oauth": "Conectado con tu cuenta de Dropi",
            "token": "Conectado con DROPI_MCP_TOKEN",
        }.get(mode or "", None),
    )
    whatsapp = _entry(
        "whatsapp",
        "WhatsApp",
        "api",
        bool(settings.whatsapp_token and settings.whatsapp_phone_number_id),
        detail=f"Número {settings.whatsapp_phone_number_id}"
        if settings.whatsapp_phone_number_id
        else None,
    )
    shopify = _entry(
        "shopify",
        "Shopify",
        "api",
        bool(
            settings.shopify_shop_domain
            and settings.shopify_client_id
            and settings.shopify_client_secret
        ),
        detail=settings.shopify_shop_domain or None,
    )
    claude = _entry(
        "claude",
        "Claude",
        "api",
        bool(settings.anthropic_api_key),
        detail=settings.assistant_model if settings.anthropic_api_key else None,
    )
    entries = [dropi, whatsapp, shopify, claude]
    if settings.demo_mode:
        _demo_entries(entries)
    return entries


@router.get(
    "/alerts",
    dependencies=[Depends(require_auth)],
    summary="List integration alerts",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def integration_alerts(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> list[dict[str, Any]]:
    """Integrations that stopped working (e.g. Dropi's session died). [] when all is well."""
    if settings.demo_mode:
        from app.services.dropi import active_dropi_mcp

        if not getattr(active_dropi_mcp(), "real_connected", False):
            # The simulated Dropi cannot fail; the others (e.g. the demo's "Sin crédito" of
            # Anthropic) still show.
            alerts = await list_alerts(session)
            return [a for a in alerts if a["key"] not in ("dropi", "dropi_wallet")]
    return await list_alerts(session)


@router.get(
    "/health",
    dependencies=[Depends(require_auth)],
    summary="Health of each integration",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def integrations_health(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> list[dict[str, Any]]:
    """Status (ok | warn | down), a short Spanish detail and check time for Dropi MCP,
    WhatsApp, Anthropic and Shopify, from what TuyOS already recorded (no external calls)."""
    return await check_integrations(session, settings)


def _demo_entries(entries: list[dict[str, Any]]) -> None:
    """Demo mode: say which integrations are simulated (production output is untouched)."""
    from app.services.demo_dropi import DEMO_TOOLS
    from app.services.dropi import active_dropi_mcp

    by_key = {e["key"]: e for e in entries}
    session = active_dropi_mcp()
    dropi = by_key["dropi"]
    if getattr(session, "real_connected", False):
        dropi["simulated"] = False
        dropi["detail"] = f"{dropi['detail'] or 'Conectado'} · pedidos de demo simulados"
    else:
        dropi.update(
            connected=True,
            mode="demo",
            simulated=True,
            url=None,
            expires_at=None,
            last_error=None,
            tools=[t["name"] for t in DEMO_TOOLS],
            detail="Dropi simulado (modo demo): mismas herramientas del MCP oficial",
        )
    by_key["whatsapp"].update(
        connected=True,
        simulated=True,
        detail="Simulado: los mensajes quedan en Chats, no salen a Meta",
    )
    by_key["shopify"].update(
        connected=True, simulated=True, detail="Pedidos de ejemplo desde el panel Demo"
    )
    by_key["claude"]["simulated"] = False


@router.post(
    "/dropi/connect",
    dependencies=[Depends(require_auth)],
    summary="Start the Dropi OAuth login",
    responses={
        400: {"description": "OAuth discovery or registration failed"},
        401: {"description": "Missing, invalid or expired panel token"},
    },
)
async def dropi_connect(oauth: McpOAuth = Depends(get_oauth)) -> dict[str, str]:
    """Return the Dropi authorization URL (OAuth 2.1 with PKCE) for the browser to open."""
    try:
        return {"authorize_url": await oauth.start()}
    except McpOAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/dropi/callback",
    summary="Finish the Dropi OAuth login",
    responses={
        302: {"description": "Redirect to the integrations page"},
    },
)
async def dropi_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
    oauth: McpOAuth = Depends(get_oauth),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Public: Dropi's authorization server redirects the browser here.

    Redirects to /integraciones with dropi=ok, or dropi=error and a reason.
    """
    base = f"{settings.public_url}/integraciones"
    if error:
        reason = error_description or error
    else:
        try:
            await oauth.finish(code, state)
            return RedirectResponse(f"{base}?dropi=ok", status_code=302)
        except McpOAuthError as exc:
            reason = str(exc)
    return RedirectResponse(f"{base}?dropi=error&reason={quote(reason[:300])}", status_code=302)


@router.post(
    "/dropi/disconnect",
    dependencies=[Depends(require_auth)],
    summary="Disconnect Dropi",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def dropi_disconnect(oauth: McpOAuth = Depends(get_oauth)) -> dict[str, bool]:
    """Disconnect the stored Dropi OAuth login."""
    await oauth.disconnect()
    return {"ok": True}


@router.post(
    "/dropi/test",
    dependencies=[Depends(require_auth)],
    summary="Test the Dropi connection",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def dropi_test(
    oauth: McpOAuth = Depends(get_oauth),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the MCP tools to prove the session works; store their names and clear the alert.

    In demo mode without a real session it answers from the simulated tool list.
    """
    if settings.demo_mode:
        from app.services.demo_dropi import DEMO_TOOLS
        from app.services.dropi import active_dropi_mcp

        demo_session = active_dropi_mcp()
        if not getattr(demo_session, "real_connected", False):
            return {"ok": True, "tools": [dict(t) for t in DEMO_TOOLS], "error": None}
    mcp = DropiMcpSession(oauth, settings)
    try:
        tools = await mcp.list_tools()
    except Exception as exc:
        message = str(exc)[:300]
        await oauth.set_tools(None, message)
        return {"ok": False, "tools": [], "error": message}
    await oauth.set_tools([t["name"] for t in tools])
    await clear_alert("dropi", session_factory=fixed_session(session))
    return {"ok": True, "tools": tools, "error": None}
