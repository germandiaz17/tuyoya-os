"""Integration health: one cheap check per integration, and an arq cron that alerts on failures.

Only what TuyOS already records is read (no external calls): Dropi's stored login and alert,
the WhatsApp send statuses, the `assistant_failed` / `chat_answered` order events and the last
Shopify webhook receipt. `check_health(ctx)` runs every 10 minutes: it raises an alert (one push
every 6 h, see alerts.py) when an integration is down and clears it when it recovers.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import Message, MessageDirection, OrderEvent, Setting, WebhookReceipt
from app.services.alerts import SETTING_KEY, clear_alert, raise_alert
from app.services.mcp_oauth import McpOAuth, fixed_session

log = logging.getLogger(__name__)

WINDOW = timedelta(hours=2)
# Health key -> alert key. The worker already raises "assistant" when the assistant fails.
ALERT_KEYS = {
    "whatsapp": "whatsapp",
    "anthropic": "assistant",
    "shopify": "shopify",
    "backup": "backup",
    "meta_ads": "meta",
}
BACKUP_OK_HOURS = 26
BACKUP_DOWN_HOURS = 50
# Dropi is alerted by the keepalive / OAuth refresh itself; health only reports it.


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _ago(moment: datetime, now: datetime) -> str:
    minutes = max(int((now - moment).total_seconds() // 60), 0)
    if minutes < 60:
        return f"hace {minutes} min"
    if minutes < 60 * 48:
        return f"hace {minutes // 60} h"
    return f"hace {minutes // 1440} días"


def _item(key: str, name: str, status: str, detail: str, now: datetime) -> dict[str, Any]:
    return {
        "key": key,
        "name": name,
        "status": status,
        "detail": detail,
        "checked_at": now.isoformat(),
    }


def explain_assistant_error(error: str) -> tuple[str, str]:
    """(status, Spanish detail) for the text of an assistant failure."""
    low = error.lower()
    if "credit balance" in low or "billing" in low or "purchase credits" in low:
        return "down", "Sin crédito en la API de Anthropic: recarga en la Console"
    if "invalid x-api-key" in low or "authentication" in low or "401" in low:
        return "down", "La clave de Anthropic no es válida: revisa ANTHROPIC_API_KEY"
    if "rate" in low and "limit" in low or "429" in low or "overloaded" in low or "529" in low:
        return "warn", "Anthropic está saturado o limitando: reintentando solo"
    return "down", f"El asistente falló: {error[:90]}" if error else "El asistente falló"


async def _dropi(session: AsyncSession, settings: Settings, now: datetime) -> dict[str, Any]:
    if settings.demo_mode:
        from app.services.dropi import active_dropi_mcp

        if not getattr(active_dropi_mcp(), "real_connected", False):
            return _item("dropi", "Dropi MCP", "ok", "Simulado (modo demo)", now)
    status = await McpOAuth(settings, fixed_session(session)).status()
    row = await session.get(Setting, SETTING_KEY)
    alert = ((row.value if row and row.value else {}).get("dropi") or {}).get("message")
    if not status["connected"] and not settings.dropi_mcp_token:
        return _item("dropi", "Dropi MCP", "down", "Sin conectar: inicia sesión con Dropi", now)
    if alert:
        return _item("dropi", "Dropi MCP", "down", f"Sesión caída: {alert}"[:140], now)
    if status["last_error"]:
        error = f"Última prueba falló: {status['last_error']}"
        return _item("dropi", "Dropi MCP", "warn", error[:140], now)
    return _item("dropi", "Dropi MCP", "ok", "Conectado", now)


async def _whatsapp(session: AsyncSession, settings: Settings, now: datetime) -> dict[str, Any]:
    if settings.demo_mode:
        return _item("whatsapp", "WhatsApp", "ok", "Simulado (modo demo)", now)
    if not (settings.whatsapp_token and settings.whatsapp_phone_number_id):
        return _item("whatsapp", "WhatsApp", "down", "Sin configurar: faltan token o número", now)
    rows = (
        await session.execute(
            select(Message.status, Message.created_at)
            .where(
                Message.direction == MessageDirection.OUTBOUND,
                Message.created_at >= now - WINDOW,
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(30)
        )
    ).all()
    failed = [r for r in rows if r.status == "failed"]
    # Sends the API refused never became a Message: they only leave a whatsapp_send_failed event.
    send_errors = (
        await session.execute(
            select(func.count())
            .select_from(OrderEvent)
            .where(OrderEvent.type == "whatsapp_send_failed", OrderEvent.created_at >= now - WINDOW)
        )
    ).scalar_one()
    total = len(failed) + send_errors
    last_ok = bool(rows) and rows[0].status != "failed"
    if total >= 2 and not (last_ok and not send_errors):
        return _item(
            "whatsapp", "WhatsApp", "down",
            f"Fallan los envíos: {total} mensajes con error en las últimas 2 h", now,
        )
    if total:
        return _item(
            "whatsapp", "WhatsApp", "warn",
            f"{total} mensaje(s) con error en las últimas 2 h", now,
        )
    return _item("whatsapp", "WhatsApp", "ok", "Envíos sin errores", now)


async def _anthropic(session: AsyncSession, settings: Settings, now: datetime) -> dict[str, Any]:
    no_key = not settings.anthropic_api_key
    if no_key and not settings.demo_mode:
        return _item(
            "anthropic", "Anthropic", "warn",
            "Sin clave: el asistente no responde (solo reglas básicas)", now,
        )
    events = (
        await session.execute(
            select(OrderEvent.type, OrderEvent.data, OrderEvent.created_at)
            .where(
                OrderEvent.type.in_(["assistant_failed", "chat_answered"]),
                OrderEvent.created_at >= now - WINDOW,
            )
            .order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc())
            .limit(1)
        )
    ).first()
    if events is not None and events.type == "assistant_failed":
        status, detail = explain_assistant_error(str((events.data or {}).get("error", "")))
        return _item("anthropic", "Anthropic", status, detail, now)
    if no_key:  # demo mode only: the failure above is the panel's simulated one
        return _item(
            "anthropic", "Anthropic", "warn",
            "Sin clave: el asistente no responde (solo reglas básicas)", now,
        )
    return _item("anthropic", "Anthropic", "ok", "El asistente responde", now)


async def _shopify(session: AsyncSession, settings: Settings, now: datetime) -> dict[str, Any]:
    if settings.demo_mode:
        return _item("shopify", "Shopify", "ok", "Simulado (modo demo)", now)
    s = settings
    if not (s.shopify_shop_domain and s.shopify_client_id and s.shopify_client_secret):
        return _item("shopify", "Shopify", "warn", "Sin configurar: faltan datos de la tienda", now)
    last = _aware(
        (
            await session.execute(
                select(func.max(WebhookReceipt.received_at)).where(
                    WebhookReceipt.source == "shopify"
                )
            )
        ).scalar()
    )
    if last is None:
        return _item("shopify", "Shopify", "warn", "Configurado; aún no llega ningún pedido", now)
    return _item("shopify", "Shopify", "ok", f"Último pedido recibido {_ago(last, now)}", now)


META_FRESH_HOURS = 3


async def _meta_ads(session: AsyncSession, settings: Settings, now: datetime) -> dict[str, Any]:
    """Meta Ads: configured, and the hourly insights sync finished less than 3 h ago."""
    name = "Meta Ads"
    if settings.demo_mode and not settings.meta_configured:
        return _item("meta_ads", name, "ok", "Simulado (modo demo)", now)
    if not settings.meta_configured:
        return _item("meta_ads", name, "warn", "Sin configurar: falta META_ADS_TOKEN", now)
    row = await session.get(Setting, "meta_synced_at")
    try:
        last = _aware(datetime.fromisoformat(str((row.value or {}).get("at")))) if row else None
    except ValueError:
        last = None
    if last is None:
        return _item("meta_ads", name, "warn", "Configurado; aún no sincroniza el gasto", now)
    detail = f"Último gasto sincronizado {_ago(last, now)}"
    if now - last >= timedelta(hours=META_FRESH_HOURS):
        return _item("meta_ads", name, "down", detail, now)
    return _item("meta_ads", name, "ok", detail, now)


def _backup(settings: Settings, now: datetime) -> dict[str, Any]:
    """Daily pg_dump written by the `backup` service: last_backup.json in `backup_dir`."""
    name = "Respaldo diario"
    path = Path(settings.backup_dir) / "last_backup.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        if settings.demo_mode:  # no backup service in a quick demo: not a failure
            return _item("backup", name, "ok", "Simulado (modo demo)", now)
        return _item("backup", name, "warn", "Sin respaldos todavía", now)
    except (OSError, ValueError):
        return _item("backup", name, "warn", "No se puede leer last_backup.json", now)
    if not data.get("ok"):
        error = str(data.get("error") or "error desconocido")
        return _item("backup", name, "down", f"El respaldo falló: {error}"[:140], now)
    try:
        moment = _aware(datetime.fromisoformat(str(data.get("time", "")).replace("Z", "+00:00")))
    except ValueError:
        moment = None
    if moment is None:
        return _item("backup", name, "warn", "last_backup.json sin fecha válida", now)
    hours = max((now - moment).total_seconds() / 3600, 0)
    try:
        size = f" · {int(data.get('size_bytes') or 0) / 1_000_000:.1f} MB"
    except (TypeError, ValueError):
        size = ""
    detail = f"Último respaldo hace {int(hours)} h{size}"
    if hours >= BACKUP_DOWN_HOURS:
        return _item("backup", name, "down", detail, now)
    if hours >= BACKUP_OK_HOURS:
        return _item("backup", name, "warn", detail, now)
    return _item("backup", name, "ok", detail, now)


async def check_integrations(
    session: AsyncSession, settings: Settings | None = None, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Status of Dropi, WhatsApp, Anthropic, Shopify, Meta Ads and the daily backup."""
    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    return [
        await _dropi(session, settings, now),
        await _whatsapp(session, settings, now),
        await _anthropic(session, settings, now),
        await _shopify(session, settings, now),
        await _meta_ads(session, settings, now),
        _backup(settings, now),
    ]


async def check_health(ctx: dict) -> str:
    """arq cron, every 10 minutes: alert (one push per 6 h) when an integration is down and
    clear the alert when it recovers. Returns "ok" or the comma-separated keys that are down."""
    from app import db

    settings = get_settings()
    async with db.SessionLocal() as session:
        items = await check_integrations(session, settings)
    down = []
    for item in items:
        alert_key = ALERT_KEYS.get(item["key"])
        if alert_key is None:
            continue
        if item["status"] == "down":
            down.append(item["key"])
            await raise_alert(alert_key, item["detail"], settings=settings)
        else:
            await clear_alert(alert_key)
    return ",".join(down) or "ok"
