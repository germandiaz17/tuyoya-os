"""Shipment sync and sweep.

`sync_shipments` copies Dropi's status of every open order into TuyOS through `apply_shipment`
(the single path that maps Dropi to order states). It runs every 15 minutes (worker job) and at
the start of each sweep.
The sweep runs twice a day (08:00 and 19:30 Bogotá) and on demand from the panel. It produces a
report with: incidents (novedad), stalled shipments, orders waiting for their guide, orders being
returned, orders waiting at the carrier office, wallet balance. Customers with an order at the
office get up to 3 reminders (day 0, 2 and 4).
Invariants:
- Only reads Dropi; it never creates or cancels Dropi orders.
- Without a configured Dropi the report is returned empty (`configured: false`).
- The wallet balance is None with the MCP (it has no wallet tool), so no balance alert.
Tests: tests/test_sweep.py, tests/test_dropi_sync.py, tests/test_reminders.py
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.models import Message, MessageDirection, Order, OrderStatus
from app.services.dropi import DropiClient
from app.services.dropi_status import normalize
from app.services.novelty import WAIT_REMINDER_HOURS, novelty_action
from app.services.orders import add_event
from app.services.shipments import apply_shipment
from app.services.templates import OFFICE, get_template
from app.services.whatsapp import WhatsAppClient, WhatsAppError

log = logging.getLogger(__name__)

FINAL = (OrderStatus.DELIVERED, OrderStatus.RETURNED, OrderStatus.CANCELLED, OrderStatus.TEST)
SYNC_CLOSED = (OrderStatus.DELIVERED, OrderStatus.RETURNED, OrderStatus.TEST)
CANCELLED_SYNC_DAYS = 30  # a cancelled order is still checked this long (Dropi may still hold it)
OFFICE_REMINDER_DAYS = (0, 2, 4)  # days since the order reached the office


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _is_stalled(status: OrderStatus, days: int, settings: Settings) -> bool:
    """True when a dispatched or in-transit order has not changed for its threshold days."""
    if status == OrderStatus.DISPATCHED:
        return days >= settings.dispatched_stalled_days
    if status == OrderStatus.IN_TRANSIT:
        return days >= settings.transit_stalled_days
    return False


def _awaiting_guide_stalled(status: OrderStatus, days: int, settings: Settings) -> bool:
    return status == OrderStatus.AWAITING_GUIDE and days >= settings.awaiting_guide_stalled_days


def _item(order: Order, days: int, dropi_status: str) -> dict[str, Any]:
    return {
        "order_id": order.id,
        "name": order.shopify_name,
        "customer": order.customer_name,
        "phone": order.phone,
        "city": order.city,
        "status": dropi_status,
        "days": days,
        "tracking": order.tracking_code,
    }


async def _remind_office(
    session: AsyncSession,
    order: Order,
    days: int,
    whatsapp: WhatsAppClient,
    settings: Settings,
) -> bool:
    """Send the next office-pickup reminder if its day has come; True when one was sent.

    Reminders are counted from `office_reminder` events, so a rerun never repeats one.
    """
    sent = sum(1 for e in order.events if e.type == "office_reminder")
    if sent >= len(OFFICE_REMINDER_DAYS) or days < OFFICE_REMINDER_DAYS[sent]:
        return False
    if not order.phone or not whatsapp.configured:
        return False
    template = get_template(settings.whatsapp_template_office, OFFICE)
    params = template.params(order)
    try:
        wamid = await whatsapp.send_template(
            order.phone,
            template.name,
            settings.whatsapp_template_language,
            params,
        )
    except WhatsAppError as exc:
        add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
        return False
    session.add(
        Message(
            order_id=order.id,
            phone=order.phone,
            direction=MessageDirection.OUTBOUND,
            template=template.name,
            body=template.render(params),
            external_id=wamid,
            status="sent",
        )
    )
    add_event(order, "office_reminder", "system", {"n": sent + 1})
    return True


async def sync_shipments(
    session: AsyncSession,
    dropi: DropiClient,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Copy Dropi's status of every open order into TuyOS (one apply_shipment per order).

    Returns {"checked", "changed": [{name, from, to, dropi}], "unknown": [raw...],
    "missing_in_dropi": [name...], "notices": [(order_id, template, reason)]}. Notices are only
    returned when settings.sync_auto_notices is on; the caller queues them.
    """
    now = now or datetime.now(UTC)
    settings = settings or get_settings()
    result: dict[str, Any] = {
        "checked": 0, "changed": [], "unknown": [], "missing_in_dropi": [], "notices": [],
    }
    if not dropi.configured:
        return result
    cutoff = now - timedelta(days=CANCELLED_SYNC_DAYS)
    query = (
        select(Order)
        .where(
            Order.dropi_order_id.is_not(None),
            or_(
                Order.status.not_in((*SYNC_CLOSED, OrderStatus.CANCELLED)),
                and_(
                    Order.status == OrderStatus.CANCELLED,
                    Order.created_at >= cutoff,
                    or_(Order.dropi_status.is_(None), Order.dropi_status != "CANCELADO"),
                ),
            ),
        )
        .order_by(Order.id)
        .options(selectinload(Order.events))
    )
    orders = list((await session.execute(query)).scalars())
    if not orders:
        return result
    remote = {o.dropi_id: o for o in await dropi.get_orders([o.dropi_order_id for o in orders])}

    for order in orders:
        info = remote.get(order.dropi_order_id)
        if info is None:
            result["missing_in_dropi"].append(order.shopify_name)
            continue
        result["checked"] += 1
        before, before_dropi, seen = order.status, order.dropi_status, len(order.events)
        notices = apply_shipment(
            order, info.status, info.tracking_code, info.carrier, source="dropi"
        )
        for event in order.events[seen:]:
            event.created_at = now  # the sweep measures days from the change, in its own clock
        raw = normalize(info.status)
        if before_dropi != raw[:64]:
            add_event(order, "tool_call", "dropi", {
                "server": "dropi", "tool": "get_order", "args": {"id": order.dropi_order_id},
                "summary": f"en Dropi: {raw}"[:140], "ok": True, "ms": 0,
            })
            order.events[-1].created_at = now
            result["changed"].append({
                "name": order.shopify_name, "from": before.value, "to": order.status.value,
                "dropi": raw,
            })
            if any(e.data.get("unknown") for e in order.events[seen:] if e.type == "dropi_status"):
                result["unknown"].append(raw)
        if settings.sync_auto_notices:
            result["notices"] += [(order.id, template, reason) for template, reason in notices]
    await session.commit()
    return result


async def run_sweep(
    session: AsyncSession,
    dropi: DropiClient,
    whatsapp: WhatsAppClient,
    settings: Settings,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sync statuses, then build the report of orders that need attention.

    Each open order lands in one bucket (incident, returning, awaiting guide, stalled, at office).
    Orders missing in Dropi are listed apart. Office reminders are sent here, at most 3 per order.
    """
    now = now or datetime.now(UTC)
    report: dict[str, Any] = {
        "at": now.isoformat(),
        "configured": dropi.configured,
        "incidents": [],
        "stalled": [],
        "awaiting_guide_stalled": [],
        "returning": [],
        "at_office": [],
        "missing_in_dropi": [],
        "novelty_unanswered": [],
        "reminders_sent": 0,
        "notices": [],
        "wallet": None,
    }
    if not dropi.configured:
        return report

    synced = await sync_shipments(session, dropi, now, settings)
    report["missing_in_dropi"] = synced["missing_in_dropi"]
    report["notices"] = synced["notices"]
    missing = set(synced["missing_in_dropi"])

    query = (
        select(Order)
        .where(Order.dropi_order_id.is_not(None), Order.status.not_in(FINAL))
        .order_by(Order.id)
        .options(selectinload(Order.events))
    )
    for order in (await session.execute(query)).scalars():
        if order.shopify_name in missing:
            continue
        last = next((e for e in reversed(order.events) if e.type == "dropi_status"), None)
        days = (now - _aware(last.created_at)).days if last and last.created_at else 0
        item = _item(order, days, order.dropi_status or "")
        if order.status == OrderStatus.INCIDENT:
            report["incidents"].append(item)
            action = novelty_action(order, now)
            if (
                action
                and action["action"] == "esperar"
                and (action["hours_waiting"] or 0) >= WAIT_REMINDER_HOURS
            ):
                report["novelty_unanswered"].append({**item, **action})
        elif order.status == OrderStatus.RETURNING:
            report["returning"].append(item)
        elif _awaiting_guide_stalled(order.status, days, settings):
            report["awaiting_guide_stalled"].append(item)
        elif _is_stalled(order.status, days, settings):
            report["stalled"].append(item)
        elif order.status == OrderStatus.AT_OFFICE:
            item["risk"] = days >= settings.office_risk_days
            report["at_office"].append(item)
            if await _remind_office(session, order, days, whatsapp, settings):
                report["reminders_sent"] += 1

    balance = await dropi.wallet_balance()
    if balance is not None:
        report["wallet"] = {"balance": balance, "low": balance < settings.wallet_min_balance}
    await session.commit()
    return report
