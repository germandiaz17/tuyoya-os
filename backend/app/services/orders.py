"""Order persistence helpers: event log, status changes, Shopify upsert and manual edits.

Why: every change to an order goes through `add_event` / `set_status`, so history is complete.
Invariants:
- The event log is append-only: functions here add events, never edit or delete them.
- `set_status` always records a `status_changed` event with from, to and reason.
- A manual edit (`edit_order`) is stored in `raw["tuyos_edit"]` and re-applied on later
  Shopify updates of the same order.
Tests: tests/test_order_actions.py, tests/test_shopify_webhook.py
"""

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Order, OrderEvent, OrderStatus
from app.services.shopify import ParsedOrder


def add_event(order: Order, type_: str, source: str, data: dict[str, Any] | None = None) -> None:
    """Append an event to the order's history (never edits existing events)."""
    order.events.append(OrderEvent(type=type_, source=source, data=data or {}))


def set_status(order: Order, status: OrderStatus, reason: str, source: str = "system") -> None:
    """Change the status and record who and why in a `status_changed` event.

    Does not check that the transition is allowed: callers (apply_shipment, worker) decide.
    """
    previous = order.status
    order.status = status
    order.status_reason = reason
    add_event(
        order,
        "status_changed",
        source,
        {"from": previous.value if previous else None, "to": status.value, "reason": reason},
    )


async def upsert_from_shopify(
    session: AsyncSession, parsed: ParsedOrder, payload: dict[str, Any], test_tags: set[str]
) -> tuple[Order, bool]:
    """Create or refresh an order from a Shopify payload. Returns (order, created)."""
    query = (
        select(Order)
        .where(Order.shopify_id == parsed.shopify_id)
        .options(selectinload(Order.events))
    )
    result = await session.execute(query)
    order = result.scalar_one_or_none()
    created = order is None
    if order is None:
        order = Order(shopify_id=parsed.shopify_id, status=OrderStatus.RECEIVED, events=[])

    previous_edit = (order.raw or {}).get(EDIT_KEY)  # a manual edit survives Shopify updates

    before = {f: getattr(order, f) for f in DATA_FIELDS}
    order.shopify_name = parsed.shopify_name
    order.customer_name = parsed.customer_name
    order.phone = parsed.phone
    order.department = parsed.department
    order.city = parsed.city
    order.address1 = parsed.address1
    order.address2 = parsed.address2
    order.quantity = parsed.quantity
    order.total = parsed.total
    order.currency = parsed.currency
    order.raw = payload
    if previous_edit:
        _apply_edit(order, previous_edit)

    if created:
        add_event(order, "ingested", "shopify", {"name": parsed.shopify_name})
        if parsed.tags & test_tags:
            order.is_test = True
            set_status(order, OrderStatus.TEST, "R12: test tag")
    else:
        changed = sorted(f for f in DATA_FIELDS if getattr(order, f) != before[f])
        add_event(order, "updated", "shopify", {"changed": changed} if changed else {})

    if created:
        try:
            # A savepoint: a concurrent orders/create may insert the same shopify_id first.
            async with session.begin_nested():
                session.add(order)
                await session.flush()
        except IntegrityError:
            return await upsert_from_shopify(session, parsed, payload, test_tags)  # now it exists
    return order, created


EDIT_KEY = "tuyos_edit"
EDITABLE = (
    "quantity", "total", "address1", "address2", "customer_name", "phone", "city", "department"
)
# Fields a Shopify update can change under us; an "updated" event lists the ones that did.
DATA_FIELDS = (
    "customer_name", "phone", "department", "city", "address1", "address2", "quantity", "total"
)


def _apply_edit(order: Order, edit: dict[str, Any]) -> None:
    """Put a manual edit on the order fields and on its copy of the Shopify payload."""
    raw = dict(order.raw or {})
    if edit.get("quantity"):
        order.quantity = int(edit["quantity"])
        items = [dict(i) for i in raw.get("line_items") or []]
        if len(items) == 1:  # one product: the units change; several: only the total does
            items[0]["quantity"] = order.quantity
            raw["line_items"] = items
    if edit.get("total"):
        order.total = Decimal(str(edit["total"]))
    if edit.get("address1"):
        order.address1 = edit["address1"]
    if "address2" in edit:  # "" is a real value here: the customer's reply replaced the barrio
        order.address2 = edit["address2"]
    if edit.get("customer_name"):
        order.customer_name = edit["customer_name"]
    for field in ("phone", "city", "department"):
        if edit.get(field):
            setattr(order, field, edit[field])
    raw[EDIT_KEY] = edit
    order.raw = raw


def edit_order(
    order: Order, changes: dict[str, Any], source: str, note: str = "",
    allow_empty: tuple[str, ...] = (), log: bool = True,
) -> dict[str, Any]:
    """Change units, total or address of an order that Shopify will not let us edit (COD
    orders with pending payment). The edit is kept across later Shopify updates.
    `allow_empty` names the fields that may be set to "" (e.g. address2). With `log=False` the
    caller records its own event (the panel and the assistant keep their `edited` event)."""
    clean = {
        k: v for k, v in changes.items()
        if k in EDITABLE and (v not in (None, "", 0) or (k in allow_empty and v == ""))
    }
    if not clean:
        raise ValueError("nada que cambiar")
    before = {k: getattr(order, k) for k in clean}
    edit = {**((order.raw or {}).get(EDIT_KEY) or {}), **clean}
    _apply_edit(order, edit)
    if log:
        add_event(
            order,
            "order_edited",
            source,
            {"before": {k: str(v) for k, v in before.items()},
             "after": {k: str(v) for k, v in clean.items()}, "note": note[:200]},
        )
    return clean
