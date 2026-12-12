"""Orders API for the panel: list, summary, detail, data fixes, manual actions and notices.

Why: the owner decides what the rules cannot (confirm by phone, cancel, fix an address).
Invariants:
- Every route needs the panel token (router dependency in app.main).
- Every change goes through add_event/set_status, so the event log stays append-only.
- Shipped or closed orders refuse actions with 409 (except cancelling a shipped duplicate).
On failure: 404 unknown order, 409 not allowed, 422 invalid data; WhatsApp errors keep an event.
Tests: tests/test_order_actions.py, tests/test_notices.py
"""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.params import ListLimit, RowId
from app.config import Settings, get_settings
from app.db import get_session
from app.models import Order, OrderStatus
from app.queue import JobQueue, get_queue
from app.services.conversations import REPLY_PREFIX
from app.services.dropi_status import CONFIRM_IN_DROPI
from app.services.notices import NoticeError
from app.services.notices import send_notice as send_owner_notice
from app.services.novelty import duplicate_reason, is_duplicate_link
from app.services.orders import add_event, edit_order, set_status
from app.services.review import REVIEWABLE, review
from app.services.shopify import normalize_phone
from app.services.templates import _BY_NAME, OWNER_NOTICES

router = APIRouter(prefix="/api/orders", tags=["orders"])


class EventOut(BaseModel):
    """One entry of an order's append-only event log."""
    model_config = ConfigDict(from_attributes=True)
    type: str
    source: str
    data: dict
    created_at: datetime


class ProductLineOut(BaseModel):
    """Product title and quantity of an order line."""
    title: str
    quantity: int


class OrderOut(BaseModel):
    """Order as the panel shows it."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    shopify_name: str
    status: OrderStatus
    status_reason: str | None
    customer_name: str
    phone: str | None
    department: str
    city: str
    address1: str
    address2: str
    quantity: int
    total: Decimal
    is_test: bool
    dropi_order_id: str | None
    tracking_code: str | None = None
    carrier: str | None = None
    dropi_status: str | None = None
    products: list[ProductLineOut] = []
    novelty_action: dict | None = None
    traffic: Literal["green", "yellow", "red"] | None = None
    traffic_reason: str = ""
    margin: int | None = None
    expected_profit: int | None = None
    created_at: datetime


class OrderDetailOut(OrderOut):
    """Order plus its event log and why its carrier was chosen."""
    events: list[EventOut]
    carrier_choice: dict | None = None


@router.get(
    "",
    response_model=list[OrderOut],
    summary="List orders",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def list_orders(
    status: OrderStatus | None = None,
    traffic: Literal["green", "yellow", "red"] | None = None,
    limit: ListLimit = 50,
    session: AsyncSession = Depends(get_session),
) -> list[Order]:
    """Newest first, optionally filtered by status and traffic light. limit: 1 to 200.

    The traffic light is computed from each order's events, so it filters in Python: `limit`
    counts the orders that match, not the ones scanned.
    """
    query = select(Order).options(selectinload(Order.events)).order_by(Order.id.desc())
    if status:
        query = query.where(Order.status == status)
    cap = limit
    if traffic is None:
        return list((await session.execute(query.limit(cap))).scalars())
    rows = (await session.execute(query)).scalars()
    return [o for o in rows if o.traffic == traffic][:cap]


ATTENTION = (OrderStatus.EXCEPTION, OrderStatus.INCIDENT, OrderStatus.NEEDS_INFO)
SHIPPING = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.RETURNING,
)
REPLIED = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.RETURNING,
)
PRIORITY = {OrderStatus.EXCEPTION: 0, OrderStatus.INCIDENT: 1, OrderStatus.NEEDS_INFO: 2}
FINAL = (
    OrderStatus.DELIVERED,
    OrderStatus.RETURNED,
    OrderStatus.CANCELLED,
    OrderStatus.TEST,
)


class SummaryOut(BaseModel):
    """Order counts per status and the orders that need a human."""
    counts: dict[str, int]
    attention: list[OrderOut]  # orders that need a human decision, oldest first
    traffic_counts: dict[str, int] = {}  # open orders per traffic light (green/yellow/red)


@router.get(
    "/summary",
    response_model=SummaryOut,
    summary="Get order counts and attention queue",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def summary(session: AsyncSession = Depends(get_session)) -> SummaryOut:
    """Counts per status plus the orders that need a human, at most 100.

    Exceptions, incidents, missing data, customer replies on shipped orders and orders to
    confirm in Dropi.
    """
    rows = (await session.execute(select(Order.status, func.count()).group_by(Order.status))).all()
    found = (
        (
            await session.execute(
                select(Order)
                .where(Order.status.in_(ATTENTION))
                .options(selectinload(Order.events))
                .order_by(Order.id)
            )
        )
        .scalars()
        .all()
    )
    replied = (
        (
            await session.execute(
                select(Order)
                .where(Order.status.in_(REPLIED))
                .where(Order.status_reason.startswith(REPLY_PREFIX))
                .options(selectinload(Order.events))
                .order_by(Order.id)
            )
        )
        .scalars()
        .all()
    )
    to_confirm = (
        (
            await session.execute(
                select(Order)
                .where(Order.status == OrderStatus.CONFIRMED)
                .where(Order.status_reason.startswith(CONFIRM_IN_DROPI))
                .order_by(Order.id)
            )
        )
        .scalars()
        .all()
    )
    found = [*found, *replied, *to_confirm]
    # exceptions first, then novedades and shipping orders where the customer answered
    attention = sorted(found, key=lambda o: PRIORITY.get(o.status, 1))[:100]
    open_orders = (
        (
            await session.execute(
                select(Order)
                .where(Order.status.not_in(FINAL))
                .options(selectinload(Order.events))
            )
        )
        .scalars()
        .all()
    )
    lights = {"green": 0, "yellow": 0, "red": 0}
    for order in open_orders:
        if order.traffic in lights:
            lights[order.traffic] += 1
    return SummaryOut(
        counts={status.value: n for status, n in rows},
        attention=[OrderOut.model_validate(o) for o in attention],
        traffic_counts=lights,
    )


class NoticeTemplateOut(BaseModel):
    """Notice template the owner can send by hand."""
    name: str
    body: str
    needs_reason: bool


@router.get(
    "/notice-templates",
    response_model=list[NoticeTemplateOut],
    summary="List owner notice templates",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def notice_templates() -> list[NoticeTemplateOut]:
    """Templates the owner can send by hand (they work outside the 24h window)."""
    return [
        NoticeTemplateOut(name=t.name, body=t.body, needs_reason="reason" in t.fields)
        for t in (_BY_NAME[n] for n in OWNER_NOTICES)
    ]


@router.get(
    "/{order_id}",
    response_model=OrderDetailOut,
    summary="Get an order",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Order not found"},
    },
)
async def get_order(order_id: RowId, session: AsyncSession = Depends(get_session)) -> Order:
    """One order with its append-only event log."""
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    return order


# From awaiting_guide on the order is in Dropi's hands (or closed): the panel cannot edit it.
LOCKED_FOR_EDIT = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.DELIVERED,
    OrderStatus.RETURNING,
    OrderStatus.RETURNED,
    OrderStatus.CANCELLED,
)


class OrderPatch(BaseModel):
    """Data fixes made by the owner from the panel (e.g. missing info sent by the customer)."""

    customer_name: str | None = None
    phone: str | None = None
    department: str | None = None
    city: str | None = None
    address1: str | None = None
    address2: str | None = None


@router.patch(
    "/{order_id}",
    response_model=OrderDetailOut,
    summary="Fix order data",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Order not found"},
        409: {"description": "Order already shipped or closed: its data is not editable"},
        422: {"description": "Invalid phone number"},
    },
)
async def patch_order(
    order_id: RowId,
    body: OrderPatch,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
) -> Order:
    """Edit customer or address fields and record an edited event.

    The edit is stored with `edit_order`, so a later Shopify update does not undo it. While the
    order is reviewable the rules run again and the matching WhatsApp job is queued.
    Raises 409 from awaiting_guide on (shipped, delivered, returned, cancelled) and 422 for a
    null or invalid phone.
    """
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")

    if order.status in LOCKED_FOR_EDIT:
        raise HTTPException(
            status_code=409, detail=f"el pedido está en estado {order.status}: no se editan datos"
        )

    changes: dict[str, dict[str, str | None]] = {}
    for field, value in body.model_dump(exclude_unset=True).items():
        if field == "phone":
            new = normalize_phone(value)
            if new is None:  # null, empty or not a Colombian mobile
                raise HTTPException(status_code=422, detail="teléfono no válido")
        else:
            new = (value or "").strip()
            if not new and field != "address2":
                continue  # only the barrio may be emptied; edit_order ignores the rest
        if new != getattr(order, field):
            changes[field] = {"from": getattr(order, field), "to": new}
    if not changes:
        return order
    edit_order(
        order, {k: v["to"] for k, v in changes.items()}, "owner",
        allow_empty=("address2",), log=False,
    )
    add_event(order, "edited", "owner", {"changes": changes})

    followup = None
    if order.status in REVIEWABLE:
        followup = review(order, settings, source="owner")
    await session.commit()

    if followup in (OrderStatus.VALIDATED, OrderStatus.NEEDS_INFO):
        job = "send_confirmation" if followup == OrderStatus.VALIDATED else "send_missing_info"
        await queue.enqueue(job, order.id, job_id=f"{job}:{order.id}:e{len(order.events)}")
    return order


class ActionIn(BaseModel):
    """Manual action on an order: confirm, cancel or resend_confirmation."""
    action: Literal["confirm", "cancel", "resend_confirmation"]
    note: str = ""


@router.post(
    "/{order_id}/actions",
    response_model=OrderDetailOut,
    summary="Confirm, cancel or resend an order",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Order not found"},
        409: {"description": "Order no longer accepts the action, or data incomplete"},
    },
)
async def order_action(
    order_id: RowId,
    body: ActionIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
) -> Order:
    """Manual decisions by the owner: confirm (e.g. by phone), cancel, or resend.

    Confirm and resend run the rules first. Shipped or closed orders answer 409, except
    cancelling a shipped duplicate and confirming again an order cancelled before Dropi had it.
    """
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    duplicate = None
    # An order the owner cancelled before it ever reached Dropi can be confirmed again (the
    # customer changed their mind or the cancel was a slip); closed orders stay closed.
    reopening = (
        body.action == "confirm"
        and order.status == OrderStatus.CANCELLED
        and not order.dropi_order_id
    )
    if (order.status in FINAL or order.status in SHIPPING) and not reopening:
        if body.action == "cancel" and order.status not in FINAL:
            duplicate = await is_duplicate_link(session, order)
        if duplicate is None:
            raise HTTPException(status_code=409, detail="el pedido ya no admite esta acción")

    note = body.note.strip()[:255]
    if duplicate is not None:
        note = duplicate_reason(duplicate, order)
    enqueue = False
    if body.action == "cancel":
        set_status(order, OrderStatus.CANCELLED, note or "cancelado por el dueño", "owner")
    else:
        # Both remaining actions need complete, valid data: run the rules first.
        result = review(order, settings, source="owner")
        if result != OrderStatus.VALIDATED:
            await session.commit()
            raise HTTPException(
                status_code=409, detail=f"datos incompletos o zona bloqueada: {order.status_reason}"
            )
        if body.action == "confirm":
            set_status(order, OrderStatus.CONFIRMED, note or "confirmado por el dueño", "owner")
        else:
            enqueue = True  # status stays validated; the worker sends the template
    add_event(order, "owner_action", "owner", {"action": body.action, "note": note})
    await session.commit()

    if enqueue:
        job_id = f"send_confirmation:{order.id}:o{len(order.events)}"
        await queue.enqueue("send_confirmation", order.id, job_id=job_id)
    return order


def failed_in_dropi(order: Order) -> bool:
    """True if the last thing that went wrong was a Dropi creation failure: a
    `dropi_create_failed` event after the last time the order was confirmed."""
    last_failed = last_confirmed = -1
    for index, event in enumerate(order.events):
        if event.type == "dropi_create_failed":
            last_failed = index
        elif event.type == "status_changed" and (event.data or {}).get("to") == "confirmed":
            last_confirmed = index
    return last_failed > last_confirmed


@router.post(
    "/{order_id}/retry-dropi",
    response_model=OrderDetailOut,
    summary="Retry creating the order in Dropi",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Order not found"},
        409: {"description": "Order is not an exception from a Dropi failure, or already in Dropi"},
    },
)
async def retry_dropi(order_id: RowId, session: AsyncSession = Depends(get_session)) -> Order:
    """Put an order that Dropi refused back to confirmed so the worker creates it again.

    Only from exception, only without a Dropi id and only after a `dropi_create_failed`.
    Confirming resets the worker's retry count; the worker's dispatch picks the order up within
    a minute (it first asks Dropi whether the order already exists, so nothing is duplicated).
    """
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    if order.dropi_order_id:
        raise HTTPException(status_code=409, detail="el pedido ya existe en Dropi")
    if order.status != OrderStatus.EXCEPTION or not failed_in_dropi(order):
        raise HTTPException(
            status_code=409, detail="solo se reintenta un pedido en excepción por fallo en Dropi"
        )
    set_status(order, OrderStatus.CONFIRMED, "reintento en Dropi pedido por el dueño", "owner")
    add_event(order, "owner_action", "owner", {"action": "retry_dropi", "note": ""})
    await session.commit()
    return order


class NoticeIn(BaseModel):
    """Template name and, when it needs one, the reason to send."""
    template: str
    reason: str = ""


@router.post(
    "/{order_id}/notices",
    response_model=OrderDetailOut,
    summary="Send an owner notice template",
    responses={
        400: {"description": "Template not allowed"},
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Order not found"},
        409: {"description": "Order has no phone or no guide yet"},
        422: {"description": "Reason required for this template"},
        502: {"description": "WhatsApp send failed"},
        503: {"description": "WhatsApp not configured"},
    },
)
async def send_notice(
    order_id: RowId,
    body: NoticeIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Order:
    """Send one of the owner notice templates (novedad, dirección, guía...) to the customer.

    The WhatsApp send and its result are recorded as events on the order.
    """
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    try:
        await send_owner_notice(session, settings, order, body.template, body.reason, "owner")
    except NoticeError as exc:
        await session.commit()  # keeps a whatsapp_send_failed event, if any
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    await session.commit()
    await session.refresh(order, ["events"])
    return order
