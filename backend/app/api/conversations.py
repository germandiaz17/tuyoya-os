"""Chat inbox: one conversation per customer phone, built from the messages table."""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_session
from app.models import Message, MessageDirection, Order, OrderStatus, utcnow
from app.queue import JobQueue, get_queue
from app.services.conversations import ASSISTED, mark_reply_handled
from app.services.shopify import normalize_phone
from app.services.whatsapp import WhatsAppClient, WhatsAppError, get_whatsapp

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

WINDOW = timedelta(hours=24)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class MessageOut(BaseModel):
    """One WhatsApp message, inbound or outbound."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    order_id: int | None
    direction: MessageDirection
    template: str | None
    body: str
    status: str
    created_at: datetime


class ConversationOut(BaseModel):
    """Inbox row: last message of a phone plus its latest order."""
    phone: str
    customer_name: str | None
    order_id: int | None
    order_name: str | None
    order_status: OrderStatus | None
    order_traffic: str | None = None  # traffic light of that order
    last_message: str
    last_direction: MessageDirection
    last_at: datetime
    unread: int


class ThreadOut(BaseModel):
    """Full conversation of a phone with its orders and 24 h window."""
    phone: str
    customer_name: str | None
    orders: list[dict]
    window_open: bool
    window_closes_at: datetime | None
    messages: list[MessageOut]


class SendIn(BaseModel):
    """Free text to send inside the 24 h window."""
    text: str = Field(min_length=1, max_length=4000)


def _phone(raw: str) -> str:
    phone = normalize_phone(raw if raw.startswith("+") else "+" + raw.strip())
    if phone is None:
        raise HTTPException(status_code=422, detail="teléfono no válido")
    return phone


async def _window(session: AsyncSession, phone: str) -> datetime | None:
    """When the 24h free-text window closes (None if closed or never opened)."""
    last = (
        await session.execute(
            select(func.max(Message.created_at)).where(
                Message.phone == phone, Message.direction == MessageDirection.INBOUND
            )
        )
    ).scalar_one_or_none()
    if last is None:
        return None
    closes = _aware(last) + WINDOW
    return closes if closes > datetime.now(UTC) else None


@router.get(
    "",
    response_model=list[ConversationOut],
    summary="List WhatsApp conversations",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def list_conversations(
    unread_only: bool = False, session: AsyncSession = Depends(get_session)
) -> list[ConversationOut]:
    """One row per customer phone, newest first, with the last message and the unread count.

    unread_only hides conversations with nothing unread.
    """
    last_ids = select(func.max(Message.id)).group_by(Message.phone)
    lasts = (await session.execute(select(Message).where(Message.id.in_(last_ids)))).scalars().all()
    unread = dict(
        (
            await session.execute(
                select(Message.phone, func.count())
                .where(Message.direction == MessageDirection.INBOUND, Message.read_at.is_(None))
                .group_by(Message.phone)
            )
        ).all()
    )
    out = []
    for last in lasts:
        if unread_only and not unread.get(last.phone):
            continue
        order = (
            await session.execute(
                select(Order)
                .where(Order.phone == last.phone)
                .options(selectinload(Order.events))
                .order_by(Order.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        out.append(
            ConversationOut(
                phone=last.phone,
                customer_name=order.customer_name if order else None,
                order_id=order.id if order else None,
                order_name=order.shopify_name if order else None,
                order_status=order.status if order else None,
                order_traffic=order.traffic if order else None,
                last_message=last.body[:140],
                last_direction=last.direction,
                last_at=last.created_at,
                unread=unread.get(last.phone, 0),
            )
        )
    out.sort(key=lambda c: _aware(c.last_at), reverse=True)
    return out


@router.get(
    "/{phone}",
    response_model=ThreadOut,
    summary="Get one conversation",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "No messages for that phone"},
        422: {"description": "Invalid phone number"},
    },
)
async def get_thread(phone: str, session: AsyncSession = Depends(get_session)) -> ThreadOut:
    """Messages for a phone, its orders and whether the 24 h free-text window is still open."""
    phone = _phone(phone)
    messages = (
        (await session.execute(select(Message).where(Message.phone == phone).order_by(Message.id)))
        .scalars()
        .all()
    )
    if not messages:
        raise HTTPException(status_code=404, detail="sin conversación")
    orders = (
        (
            await session.execute(
                select(Order)
                .where(Order.phone == phone)
                .options(selectinload(Order.events))
                .order_by(Order.id.desc())
            )
        )
        .scalars()
        .all()
    )
    closes = await _window(session, phone)
    return ThreadOut(
        phone=phone,
        customer_name=orders[0].customer_name if orders else None,
        orders=[
            {"id": o.id, "name": o.shopify_name, "status": o.status.value, "total": str(o.total),
             "traffic": o.traffic}
            for o in orders
        ],
        window_open=closes is not None,
        window_closes_at=closes,
        messages=[MessageOut.model_validate(m) for m in messages],
    )


@router.post(
    "/{phone}/read",
    summary="Mark a conversation as read",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        422: {"description": "Invalid phone number"},
    },
)
async def mark_read(phone: str, session: AsyncSession = Depends(get_session)) -> dict[str, int]:
    """Mark the unread inbound messages of that phone as read and return how many."""
    phone = _phone(phone)
    result = await session.execute(
        update(Message)
        .where(
            Message.phone == phone,
            Message.direction == MessageDirection.INBOUND,
            Message.read_at.is_(None),
        )
        .values(read_at=utcnow())
    )
    await session.commit()
    return {"marked": result.rowcount or 0}


@router.post(
    "/{phone}/messages",
    response_model=MessageOut,
    status_code=201,
    summary="Send a WhatsApp text",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        409: {"description": "Customer window (24 h) closed: only templates can be sent"},
        422: {"description": "Invalid phone number"},
        502: {"description": "WhatsApp rejected the message"},
        503: {"description": "WhatsApp not configured"},
    },
)
async def send_message(
    phone: str,
    body: SendIn,
    session: AsyncSession = Depends(get_session),
    whatsapp: WhatsAppClient = Depends(get_whatsapp),
) -> Message:
    """Send free text to the customer and store it as an outbound message.

    Only inside the 24 h window; the latest order's pending reply is marked as handled.
    """
    phone = _phone(phone)
    if not whatsapp.configured:
        raise HTTPException(status_code=503, detail="WhatsApp sin configurar")
    if await _window(session, phone) is None:
        raise HTTPException(
            status_code=409,
            detail="Pasaron más de 24 h desde el último mensaje del cliente: solo se pueden "
            "enviar plantillas aprobadas.",
        )
    try:
        wamid = await whatsapp.send_text(phone, body.text)
    except WhatsAppError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    order = (
        await session.execute(
            select(Order).where(Order.phone == phone).order_by(Order.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    message = Message(
        order_id=order.id if order else None,
        phone=phone,
        direction=MessageDirection.OUTBOUND,
        body=body.text,
        external_id=wamid,
        status="sent",
    )
    session.add(message)
    if order is not None:
        mark_reply_handled(order)
    await session.commit()
    return message


class ReanswerOut(BaseModel):
    """Which order and message the assistant will answer."""
    order_id: int
    message_id: int


@router.post(
    "/{phone}/reanswer",
    response_model=ReanswerOut,
    summary="Re-answer the last customer message",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "No order or no customer message for that phone"},
        409: {"description": "Window closed, already answered, or the order is not assisted"},
        422: {"description": "Invalid phone number"},
    },
)
async def reanswer(
    phone: str,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> ReanswerOut:
    """Queue the chat assistant for the customer's last message when nobody answered it
    (e.g. the assistant was down). Only inside the 24 h window, only when no reply (ours or the
    assistant's) came after that message, and only for orders the assistant handles."""
    phone = _phone(phone)
    order = (
        await session.execute(
            select(Order)
            .where(Order.phone == phone)
            .order_by(Order.id.desc())
            .limit(1)
            .options(selectinload(Order.events), selectinload(Order.messages))
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="no hay pedido para ese teléfono")
    messages = sorted(order.messages, key=lambda m: m.id)
    inbound = [m for m in messages if m.direction == MessageDirection.INBOUND]
    if not inbound:
        raise HTTPException(status_code=404, detail="el cliente no ha escrito")
    last = inbound[-1]
    if await _window(session, phone) is None:
        raise HTTPException(status_code=409, detail="pasaron más de 24 h: solo plantillas")
    if order.status not in ASSISTED:
        raise HTTPException(
            status_code=409, detail="el asistente no atiende pedidos en este estado"
        )
    answered = any(
        e.type == "chat_answered" and (e.data or {}).get("message_id") == last.id
        for e in order.events
    )
    if answered or any(
        m.direction == MessageDirection.OUTBOUND and m.id > last.id for m in messages
    ):
        raise HTTPException(status_code=409, detail="ese mensaje ya tiene respuesta")
    stamp = int(utcnow().timestamp())
    await queue.enqueue(
        "answer_customer", order.id, last.id, job_id=f"answer_customer:{last.id}:re{stamp}"
    )
    return ReanswerOut(order_id=order.id, message_id=last.id)
