"""Shipment tracking: the single place where a Dropi status becomes an order state.

Callers: the dispatch job, the 15-minute sync and the sweep (Dropi's MCP), the agents' tool
`actualizar_envio`, and the Shopify webhook (Dropify writes the guide into the fulfillment).
`apply_shipment` records the change and returns the customer notices it calls for; the caller
queues them (worker job `send_auto_notice`), so a notice goes out once per change.
Invariants:
- One classifier (dropi_status.classify); statuses it does not know keep the order's state
  and are flagged `unknown` in the `dropi_status` event.
- Delivered, returned and test orders are not moved; a human decision (an exception that
  did not come from Dropi) is not overwritten.
- A cancelled order that Dropi still ships becomes an exception ("anúlalo en Dropi").
Tests: tests/test_shipments.py, tests/test_dropi_sync.py, tests/test_notices.py
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models import Order, OrderStatus
from app.services.dropi_status import (
    CONFIRM_IN_DROPI,
    INFORMATIONAL,
    OUT_FOR_DELIVERY,
    PENDING_CONFIRMATION,
    classify,
    normalize,
)
from app.services.notices import already_sent
from app.services.orders import add_event, set_status

log = logging.getLogger(__name__)

# Decided orders: Dropi only adds to their history. (CANCELLED has its own rule.)
CLOSED = (OrderStatus.DELIVERED, OrderStatus.RETURNED, OrderStatus.TEST)
# Dropi statuses that mean a shipment exists (or is being prepared) for the order.
SHIPPING_STATES = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.RETURNING,
)


def fulfillment_tracking(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """Tracking number and carrier from a Shopify order payload (the last fulfillment wins)."""
    for f in reversed(payload.get("fulfillments") or []):
        number = f.get("tracking_number") or next(iter(f.get("tracking_numbers") or []), None)
        if number:
            return str(number), (f.get("tracking_company") or None)
    return None, None


INCIDENT_TEMPLATES = ("novedad_entrega", "direccion_no_encontrada")
OFFICE_TEMPLATE = "pedido_en_oficina"
OFFICE_MAX_NOTICES = 3  # first notice, then reminders every OFFICE_EVERY_DAYS
OFFICE_EVERY_DAYS = 2
GENERIC = {"", "novedad", "novedad entrega", "novedad en la entrega"}


def recently_sent(order: Order, template: str, days: int = 3) -> bool:
    """A notice of this kind went out in the last days (by hand or automatically).

    Both incident notices count as one kind: the customer was already told about the incident.
    """
    kinds = INCIDENT_TEMPLATES if template in INCIDENT_TEMPLATES else (template,)
    since = datetime.now(UTC) - timedelta(days=days)
    for e in order.events:
        if e.type == "notice_sent" and e.data.get("template") in kinds:
            when = e.created_at or datetime.now(UTC)  # not flushed yet = just now
            when = when if when.tzinfo else when.replace(tzinfo=UTC)
            if when >= since:
                return True
    return False


def office_notice_due(order: Order) -> bool:
    """The order waits at the carrier office and the customer is due a (new) pickup notice."""
    if order.status != OrderStatus.AT_OFFICE:
        return False
    sent = sum(
        1 for e in order.events
        if e.type == "notice_sent" and e.data.get("template") == OFFICE_TEMPLATE
    )
    if sent >= OFFICE_MAX_NOTICES:
        return False
    return not recently_sent(order, OFFICE_TEMPLATE, OFFICE_EVERY_DAYS)


def _incident_notice(raw: str, novelty: str) -> tuple[str, str]:
    text = normalize(f"{raw} {novelty}")
    if "DIRECCION" in text:
        return "direccion_no_encontrada", ""
    if "INTENTO" in text:
        return "novedad_entrega", "la transportadora fue a entregarlo y no logró encontrarte"
    reason = (novelty or raw).strip().lower()[:150]
    if reason in GENERIC:
        reason = "la transportadora reportó una novedad"
    return "novedad_entrega", reason


def apply_shipment(
    order: Order,
    raw_status: str,
    tracking: str | None = None,
    carrier: str | None = None,
    dropi_id: str | None = None,
    novelty: str = "",
    source: str = "dropi",
) -> list[tuple[str, str]]:
    """Update the order from a Dropi status. Returns [(template, reason)] to send."""
    raw = normalize(raw_status)
    if tracking:
        order.tracking_code = tracking.strip()[:64]
    if carrier:
        order.carrier = carrier.strip().upper()[:64]
    if dropi_id:
        order.dropi_order_id = str(dropi_id).strip()[:32]
    if not raw:
        return []
    order.dropi_status = raw[:64]

    new = classify(raw)
    unknown = new is None and raw not in INFORMATIONAL
    last = next((e for e in reversed(order.events) if e.type == "dropi_status"), None)
    changed = last is None or last.data.get("status") != raw or bool(
        novelty and last.data.get("novelty") != novelty
    )
    if changed:
        data: dict[str, Any] = {"status": raw, "novelty": novelty[:200]}
        if unknown:
            data["unknown"] = True
            log.warning("unknown Dropi status %r (order %s)", raw, order.shopify_name)
        add_event(order, "dropi_status", source, data)

    if order.status in CLOSED:
        return []  # a decided order stays as it is; the event above keeps the history
    if order.status == OrderStatus.CANCELLED:
        if new in SHIPPING_STATES:
            set_status(
                order,
                OrderStatus.EXCEPTION,
                f"Cancelado en TuyOS pero Dropi lo tiene en {raw}: anúlalo en Dropi",
                source,
            )
        return []
    if order.status == OrderStatus.EXCEPTION and not (order.status_reason or "").startswith(
        "Dropi:"
    ):
        return []  # a human decision that did not come from Dropi is not overwritten
    if new is None:
        return []  # informational or unknown: the state stays

    if raw == PENDING_CONFIRMATION:
        reason = f"{CONFIRM_IN_DROPI}: pedido {order.dropi_order_id}"
        if order.status != OrderStatus.CONFIRMED:
            set_status(order, OrderStatus.CONFIRMED, reason, source)
        else:
            order.status_reason = reason
        if not any(e.type == "dropi_needs_confirmation" for e in order.events):
            add_event(
                order, "dropi_needs_confirmation", source, {"dropi_id": order.dropi_order_id}
            )
        return []
    if new != order.status:
        set_status(order, new, f"Dropi: {raw}" + (f" ({novelty[:80]})" if novelty else ""), source)

    notices: list[tuple[str, str]] = []
    if not order.phone or order.status in (OrderStatus.AWAITING_GUIDE, OrderStatus.RETURNING):
        return notices
    if order.status in (OrderStatus.DISPATCHED, OrderStatus.IN_TRANSIT) and order.tracking_code:
        if not already_sent(order, "pedido_despachado"):
            notices.append(("pedido_despachado", ""))
    if raw in OUT_FOR_DELIVERY and changed and not already_sent(order, "sale_a_reparto"):
        notices.append(("sale_a_reparto", ""))
    if order.status == OrderStatus.INCIDENT and changed:
        template, reason = _incident_notice(raw, novelty)
        if not recently_sent(order, template):
            notices.append((template, reason))
    if office_notice_due(order):
        notices.append((OFFICE_TEMPLATE, ""))
    return notices


async def queue_notices(queue: Any, order: Order, notices: list[tuple[str, str]]) -> None:
    """Enqueue `send_auto_notice` for each notice, with a job_id that repeats only for the same
    state of the order, so a retry does not send the same notice twice.
    """
    for template, reason in notices:
        await queue.enqueue(
            "send_auto_notice",
            order.id,
            template,
            reason,
            job_id=f"auto_notice:{order.id}:{template}:{len(order.events)}",
        )

