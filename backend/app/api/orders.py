from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db import get_session
from app.models import Order, OrderStatus
from app.queue import JobQueue, get_queue
from app.services.conversations import REPLY_PREFIX
from app.services.dropi_status import CONFIRM_IN_DROPI
from app.services.notices import NoticeError
from app.services.notices import send_notice as send_owner_notice
from app.services.novelty import duplicate_reason, is_duplicate_link
from app.services.orders import add_event, set_status
from app.services.review import REVIEWABLE, review
from app.services.shopify import normalize_phone
from app.services.templates import _BY_NAME, OWNER_NOTICES

router = APIRouter(prefix="/api/orders", tags=["orders"])


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    type: str
    source: str
    data: dict
    created_at: datetime


class ProductLineOut(BaseModel):
    title: str
    quantity: int


class OrderOut(BaseModel):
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
    created_at: datetime


class OrderDetailOut(OrderOut):
    events: list[EventOut]


@router.get("", response_model=list[OrderOut])
async def list_orders(
    status: OrderStatus | None = None,
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
) -> list[Order]:
    query = (
        select(Order)
        .options(selectinload(Order.events))
        .order_by(Order.id.desc())
        .limit(min(limit, 200))
    )
    if status:
        query = query.where(Order.status == status)
    return list((await session.execute(query)).scalars())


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
    counts: dict[str, int]
    attention: list[OrderOut]  # orders that need a human decision, oldest first


@router.get("/summary", response_model=SummaryOut)
async def summary(session: AsyncSession = Depends(get_session)) -> SummaryOut:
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
    return SummaryOut(
        counts={status.value: n for status, n in rows},
        attention=[OrderOut.model_validate(o) for o in attention],
    )


class NoticeTemplateOut(BaseModel):
    name: str
    body: str
    needs_reason: bool


@router.get("/notice-templates", response_model=list[NoticeTemplateOut])
async def notice_templates() -> list[NoticeTemplateOut]:
    """Templates the owner can send by hand (they work outside the 24h window)."""
    return [
        NoticeTemplateOut(name=t.name, body=t.body, needs_reason="reason" in t.fields)
        for t in (_BY_NAME[n] for n in OWNER_NOTICES)
    ]


@router.get("/{order_id}", response_model=OrderDetailOut)
async def get_order(order_id: int, session: AsyncSession = Depends(get_session)) -> Order:
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    return order


class OrderPatch(BaseModel):
    """Data fixes made by the owner from the panel (e.g. missing info sent by the customer)."""

    customer_name: str | None = None
    phone: str | None = None
    department: str | None = None
    city: str | None = None
    address1: str | None = None
    address2: str | None = None


@router.patch("/{order_id}", response_model=OrderDetailOut)
async def patch_order(
    order_id: int,
    body: OrderPatch,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
) -> Order:
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")

    changes: dict[str, dict[str, str | None]] = {}
    for field, value in body.model_dump(exclude_unset=True).items():
        new = normalize_phone(value) if field == "phone" else (value or "").strip()
        if field == "phone" and value and new is None:
            raise HTTPException(status_code=422, detail="teléfono no válido")
        if new != getattr(order, field):
            changes[field] = {"from": getattr(order, field), "to": new}
            setattr(order, field, new)
    if not changes:
        return order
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
    action: Literal["confirm", "cancel", "resend_confirmation"]
    note: str = ""


@router.post("/{order_id}/actions", response_model=OrderDetailOut)
async def order_action(
    order_id: int,
    body: ActionIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
) -> Order:
    """Manual decisions by the owner: confirm (e.g. by phone), cancel, or resend."""
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    duplicate = None
    if order.status in FINAL or order.status in SHIPPING:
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


class NoticeIn(BaseModel):
    template: str
    reason: str = ""


@router.post("/{order_id}/notices", response_model=OrderDetailOut)
async def send_notice(
    order_id: int,
    body: NoticeIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Order:
    """Send one of the owner notice templates (novedad, dirección, guía...) to the customer."""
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
