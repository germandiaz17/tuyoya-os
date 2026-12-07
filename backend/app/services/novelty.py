"""Delivery incidents (novedades): what the customer answered and the exact next action.

Dropi's MCP neither returns the text of a novelty nor lets us solve it, so TuyOS decides and
prepares the action; the owner (or the browser agent) executes it in Dropi. Pure, no network.
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Order, OrderStatus
from app.services.conversations import NOT_A_CLEAR_YES, _clear_yes
from app.services.validation import fold

NOVELTY_TEMPLATES = ("novedad_entrega", "direccion_no_encontrada")
WAIT_REMINDER_HOURS = 24  # no reply this long: the report flags it and the follow-up re-sends
ESCALATE_HOURS = 48  # no reply this long: the owner gets a push to call the customer
MAX_AUTO_RESENDS = 2  # automatic re-sends per order and status family

NO_PHRASES = (
    "cancela", "no lo quiero", "no la quiero", "no lo necesito", "no la necesito",
    "devuelvan", "devuelva", "devuelvalo", "devolver", "no quiero", "ya no lo", "ya no la",
    "ya no quiero", "ya no necesito", "ya no me interesa", "no me interesa",
)
OFFICE_RE = re.compile(r"\b(oficina|oficinas|sucursal|recoger|recojo|recogerlo|recogerla|bodega)\b")
SCHEDULE_RE = re.compile(
    r"\ba las \d|\ba la \d|\ben la (?:manana|tarde|noche)|\bmanana\b|\bpasado manana\b|\bhoy\b"
    r"|\b(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)\b|\b\d{1,2}\s?(?:am|pm)\b"
    r"|\b(?:mediodia|medio dia)\b|\bdespues de las\b|\bantes de las\b"
)
YES_PHRASES = ("puede venir", "pueden venir", "que venga", "que vengan", "estoy en casa",
               "aqui estoy", "claro que si", "por supuesto", "los espero", "lo espero", "la espero")
YES_FIRST = {"si", "sip", "sii", "ok", "okay", "oki", "dale", "listo", "claro", "vale", "bueno",
             "perfecto"}


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9? ]+", " ", fold(text)).split())


def classify_reply(text: str) -> str:
    """"yes" | "no" | "office" | "schedule" | "other" for a customer's answer to a novelty."""
    if "?" in text or "¿" in text:
        return "other"
    norm = _norm(text)
    if not norm:
        return "other"
    padded = f" {norm} "
    if any(f" {p} " in padded for p in NO_PHRASES):
        return "no"
    if OFFICE_RE.search(norm):
        return "office"
    if re.search(r"\bya no\b", norm):
        return "no"
    if SCHEDULE_RE.search(norm):
        return "schedule"
    words = norm.split()
    if _clear_yes(text):
        return "yes"
    if any(f" {p} " in padded for p in YES_PHRASES):
        return "yes"
    if words[0] in YES_FIRST and len(words) <= 7 and not (NOT_A_CLEAR_YES & set(words)):
        return "yes"
    return "other"


def _aware(value: datetime | None, default: datetime) -> datetime:
    if value is None:
        return default
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _cas_text(order: Order) -> str:
    carrier = order.carrier or "la transportadora"
    text = (
        f"Cliente confirma que recoge en oficina {carrier} {order.city}. "
        "Por favor no reofrecer a domicilio; dejar el pedido en oficina. "
        f"Tel {order.phone or 'sin teléfono'}."
    )
    return text[:200]


def novelty_action(order: Order, now: datetime | None = None) -> dict[str, Any] | None:
    """The next step for an order in INCIDENT, or None for any other status."""
    if order.status != OrderStatus.INCIDENT:
        return None
    now = now or datetime.now(UTC)
    events = list(order.events)
    notice_idx = next(
        (
            i for i in range(len(events) - 1, -1, -1)
            if events[i].type == "notice_sent"
            and events[i].data.get("template") in NOVELTY_TEMPLATES
        ),
        None,
    )
    result: dict[str, Any] = {
        "action": "revisar", "customer_said": None, "notified_at": None,
        "hours_waiting": None, "cas_text": None, "hint": "Aún no se avisó al cliente",
    }
    if notice_idx is None:
        return result
    notified = _aware(events[notice_idx].created_at, now)
    result["notified_at"] = notified.isoformat()
    result["hours_waiting"] = max(0, int((now - notified).total_seconds() // 3600))
    replies = [e for e in events[notice_idx + 1:] if e.type == "customer_reply"]
    if not replies:
        hours = result["hours_waiting"]
        result["action"] = "esperar"
        result["hint"] = f"Esperando respuesta del cliente desde hace {hours} h"
        if hours >= WAIT_REMINDER_HOURS:
            result["hint"] += ": sin respuesta, reenviar o llamar"
        return result
    said = str(replies[-1].data.get("text") or "")
    result["customer_said"] = said or None
    kind = classify_reply(said)
    if kind in ("yes", "schedule"):
        result.update(
            action="reofrecer",
            hint="El cliente aceptó: reofrecer en Dropi (Novedades → Solucionar, SI)",
        )
    elif kind == "no":
        result.update(
            action="devolver",
            hint="El cliente rechaza: devolver en Dropi (Novedades → Solucionar, NO)",
        )
    elif kind == "office":
        result.update(
            action="caso_cas", cas_text=_cas_text(order),
            hint="El cliente recoge en oficina: abrir caso CAS con la transportadora",
        )
    else:
        result.update(action="revisar", hint="Respuesta poco clara: revisar la conversación")
    return result


async def is_duplicate_link(session: AsyncSession, order: Order) -> Order | None:
    """Another TuyOS order pointing to the same Dropi order (a duplicate to cancel)."""
    if not order.dropi_order_id:
        return None
    query = (
        select(Order)
        .where(Order.dropi_order_id == order.dropi_order_id, Order.id != order.id)
        .order_by(Order.id)
        .limit(1)
    )
    return (await session.execute(query)).scalar_one_or_none()


def duplicate_reason(other: Order, order: Order) -> str:
    return f"Duplicado de {other.shopify_name} (misma orden Dropi {order.dropi_order_id})"
