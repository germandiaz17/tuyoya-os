"""Integration alerts: a visible warning (and one push) when an integration stops working.

Stored in the `integration_alerts` setting as {key: {"message", "at", "pushed_at"}}. Raising an
alert never fails the caller: a broken alert must not hide the original problem.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import Settings, get_settings
from app.models import Setting

log = logging.getLogger(__name__)

SETTING_KEY = "integration_alerts"
ALERT_PUSH_EVERY = timedelta(hours=6)
TITLES = {
    "dropi": "Dropi desconectado",
    "assistant": "El asistente de WhatsApp no está respondiendo",
    "whatsapp": "WhatsApp no está enviando mensajes",
    "shopify": "Shopify con problemas",
    "backup": "El respaldo diario de la base de datos falló",
    "meta": "Meta Ads no está sincronizando el gasto",
    "dropi_wallet": "La wallet de Dropi no tiene saldo para crear pedidos",
}
ACTION_URL = "/integraciones"


def _open(session_factory: Callable[[], Any] | None):
    if session_factory is not None:
        return session_factory()
    from app import db  # resolved at call time so tests can swap SessionLocal

    return db.SessionLocal()


def _now() -> datetime:
    return datetime.now(UTC)


async def raise_alert(
    key: str,
    message: str,
    *,
    session_factory: Callable[[], Any] | None = None,
    settings: Settings | None = None,
) -> bool:
    """Save the alert and push it when new or not pushed in the last 6 h. Never raises.
    Returns True when a push was sent."""
    try:
        from app.services.push import send_push

        now = _now()
        async with _open(session_factory) as session:
            row = await session.get(Setting, SETTING_KEY)
            alerts = dict(row.value) if row and row.value else {}
            entry = dict(alerts.get(key) or {})
            pushed_at = entry.get("pushed_at")
            due = True
            if pushed_at:
                try:
                    due = now - datetime.fromisoformat(pushed_at) >= ALERT_PUSH_EVERY
                except ValueError:
                    due = True
            entry["message"] = message
            entry.setdefault("at", now.isoformat())
            if due:
                entry["pushed_at"] = now.isoformat()
            alerts[key] = entry
            if row is None:
                session.add(Setting(key=SETTING_KEY, value=alerts))
            else:
                row.value = alerts
            await session.commit()
            log.warning("integration alert %s: %s", key, message)
            if not due:
                return False
            payload = {
                "title": TITLES.get(key, "Integración con problemas"),
                "body": message[:140],
                "url": ACTION_URL,
            }
            await send_push(session, settings or get_settings(), payload)
            return True
    except Exception:  # noqa: BLE001
        log.exception("could not raise the %s alert", key)
        return False


async def clear_alert(key: str, *, session_factory: Callable[[], Any] | None = None) -> None:
    """Remove the alert (the integration works again). Never raises."""
    try:
        async with _open(session_factory) as session:
            row = await session.get(Setting, SETTING_KEY)
            if row is None or key not in (row.value or {}):
                return
            row.value = {k: v for k, v in row.value.items() if k != key}
            await session.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not clear the %s alert", key)


async def list_alerts(session) -> list[dict[str, Any]]:
    row = await session.get(Setting, SETTING_KEY)
    out = []
    for key, entry in sorted((row.value if row and row.value else {}).items()):
        out.append(
            {
                "key": key,
                "level": "error",
                "message": entry.get("message", ""),
                "at": entry.get("at"),
                "action_url": ACTION_URL,
            }
        )
    return out
