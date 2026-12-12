"""Customer conversations: order summary helpers and handling of inbound replies.

The WhatsApp template texts live in app/services/templates.py.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Message, MessageDirection, Order, OrderStatus
from app.services.dropi_status import CONFIRM_IN_DROPI  # noqa: F401  (re-exported)
from app.services.orders import add_event, set_status
from app.services.validation import fold
from app.services.whatsapp import InboundMessage, StatusUpdate

CLOSED = (OrderStatus.DELIVERED, OrderStatus.RETURNED, OrderStatus.CANCELLED, OrderStatus.TEST)
CONFIRM_WORDS = {"si", "si confirmo", "confirmo", "confirmado", "si, confirmo", "si confirmo."}
CANCEL_WORDS = {"cancelar pedido", "cancelar", "no confirmo"}
STATUS_RANK = {"queued": 0, "sent": 1, "delivered": 2, "read": 3}
# Shipping statuses where a customer's reply needs the owner (new address, pickup, "no estoy").
SHIPPING = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.RETURNING,
)
REPLY_PREFIX = "Cliente respondió: "
REPLY_WINDOW = timedelta(minutes=30)
# Statuses where the chat assistant reads free-text replies and answers.
ASSISTED = (
    OrderStatus.NEEDS_INFO,
    OrderStatus.AWAITING_CONFIRMATION,
    OrderStatus.CONFIRMED,
    *SHIPPING,
)
# Fast YES path: a plain affirmative only. Every word must come from a closed vocabulary, so
# "si cancelo", "si cambia la direccion" or "si 3001234567" fall through to the assistant.
YES_CORE = {
    "si", "sii", "siii", "siiii", "siiiii", "sip", "sisas", "dale", "confirmo", "confirmado",
    "correcto", "perfecto", "exacto", "afirmativo", "seguro",
}
YES_ALONE = {"de una", "por supuesto", "claro que si", "listo dale", "con gusto"}
YES_LEADS = {"ok", "okay", "oki", "listo", "claro", "bueno", "pues", "vale"}
YES_FILLER = {
    "senor", "senora", "gracias", "muchas", "por", "favor", "que", "de", "una", "lo", "la",
    "necesito", "nesecito", "quiero", "asi", "es", "tal", "cual", "esta", "bien", "acuerdo",
    "todo", "correcto", "supuesto", "despacha", "despachelo", "enviar", "envielo", "ya",
    "confirmo", "dale", "perfecto", "exacto", "mi", "pedido", "el",
}
YES_PHRASES = ("asi es", "tal cual", "esta bien", "de acuerdo", "todo bien", "todo correcto")
YES_STARTS = {"asi", "tal", "esta", "de", "todo"}
YES_EMOJI = "👍✅🆗👌🙏"
_EMOJI_RE = re.compile(f"[{YES_EMOJI}\uFE0F\U0001F3FB-\U0001F3FF]")
MAX_YES_WORDS = 6
NOT_A_CLEAR_YES = {
    "no", "pero", "cuando", "cuanto", "cuantos", "donde", "como", "que", "porque", "cambiar",
    "cambio", "otra", "otro", "otras", "otros", "antes", "despues", "mañana", "manana", "hoy",
    "cancelar", "cancela", "vez", "quiza", "quizas", "pensar", "pienso", "duda",
}


@dataclass(slots=True)
class InboundResult:
    order: Order | None
    message: Message | None
    needs_reply: bool = False  # the assistant should read it and answer
    ack: str | None = None  # "confirm" / "cancel": send the matching thank-you text


def format_cop(value: Decimal) -> str:
    return "$" + f"{int(value):,}".replace(",", ".")


def product_title(title: str) -> str:
    """Short product name for messages: Shopify titles often carry a tagline after a dash."""
    for sep in (" – ", " — ", " | ", " - "):
        if sep in title:
            title = title.split(sep, 1)[0]
    return title.strip() or "Producto"


def _variant(item: dict) -> str:
    """Size/color the customer picked ("M / Verde Militar"); "" for products without one."""
    variant = str(item.get("variant_title") or "").strip()
    return "" if variant.lower() in ("", "default title") else f" ({variant})"


def product_summary(order: Order) -> str:
    """'1 x Polo Piqué (M / Verde Militar)': the customer confirms exactly what will ship."""
    items = (order.raw or {}).get("line_items") or []
    parts = [
        f"{int(i.get('quantity') or 1)} x {product_title(i.get('title') or '')}{_variant(i)}"
        for i in items
    ]
    return " + ".join(parts) if parts else f"{order.quantity} x Producto"


def join_fields(fields: list[str]) -> str:
    if len(fields) <= 1:
        return "".join(fields)
    return ", ".join(fields[:-1]) + " y " + fields[-1]


def missing_info_text(order: Order, fields: list[str]) -> str:
    """Free text for an open chat (the customer just wrote), so no greeting."""
    name = (order.customer_name.split() or [""])[0]
    lead = f"{name}, para" if name else "Para"
    return (
        f"{lead} despachar tu pedido me falta: {join_fields(fields)}.\n\n"
        "Respóndeme por este chat con ese dato y lo envío de inmediato."
    )


def ack_text(order: Order, kind: str) -> str:
    """Reply right after the customer confirms or cancels (open chat, so no greeting)."""
    name = (order.customer_name.split() or [""])[0]
    if kind == "confirm":
        return (
            f"¡Listo{', ' + name if name else ''}! Tu pedido quedó confirmado ✅\n\n"
            f"Lo despachamos y te avisamos por este chat cuando vaya en camino. "
            f"Ten listos {format_cop(order.total)} en efectivo para pagar cuando te llegue. "
            "¡Gracias por tu compra! 🙌"
        )
    return (
        f"Listo{', ' + name if name else ''}, cancelamos tu pedido. "
        "Si cambias de opinión, escríbenos por aquí y lo retomamos."
    )


def _clear_yes(text: str) -> bool:
    """A plain affirmative: only whitelisted words, no question, number or extra content."""
    if "?" in text or "¿" in text:
        return False
    has_emoji = bool(_EMOJI_RE.search(text))
    rest = _EMOJI_RE.sub(" ", text)
    words = re.sub(r"[^a-z0-9ñ ]+", " ", fold(rest).replace("ñ", "n")).split()
    if not words:
        return has_emoji
    if " ".join(words) in YES_ALONE:
        return True
    if len(words) > MAX_YES_WORDS or not set(words) <= (YES_CORE | YES_LEADS | YES_FILLER):
        return False
    phrase = " ".join(words)
    if "no" in words or not (set(words) & YES_CORE or any(p in phrase for p in YES_PHRASES)):
        return False
    return words[0] in YES_CORE | YES_LEADS | YES_STARTS


def intent(text: str) -> str | None:
    normalized = fold(text).strip(" .!¡")
    if normalized in CONFIRM_WORDS or _clear_yes(text):
        return "confirm"
    if normalized in CANCEL_WORDS:
        return "cancel"
    return None


async def _order_for(session: AsyncSession, inbound: InboundMessage) -> Order | None:
    """Which order a message is about. A customer can have several open orders at once.

    1. A reply to one of our messages (e.g. a button on a confirmation) belongs to that order.
    2. A confirm/cancel answer goes to the newest order still waiting for confirmation.
    3. Anything else goes to the newest open order.
    """
    if inbound.context_id:
        ctx = await session.execute(
            select(Message.order_id).where(Message.external_id == inbound.context_id)
        )
        order_id = ctx.scalar_one_or_none()
        if order_id is not None:
            found = await session.execute(
                select(Order).where(Order.id == order_id).options(selectinload(Order.events))
            )
            order = found.scalar_one_or_none()
            if order is not None:
                return order

    base = (
        select(Order)
        .where(Order.phone == inbound.phone, Order.status.not_in(CLOSED))
        .order_by(Order.id.desc())
        .limit(1)
        .options(selectinload(Order.events))
    )
    if intent(inbound.text):
        waiting = base.where(Order.status == OrderStatus.AWAITING_CONFIRMATION)
        order = (await session.execute(waiting)).scalar_one_or_none()
        if order is not None:
            return order
    return (await session.execute(base)).scalar_one_or_none()


def _recent_reply(order: Order) -> bool:
    last = next((e for e in reversed(order.events) if e.type == "customer_reply"), None)
    if last is None:
        return False
    when = last.created_at or datetime.now(UTC)  # not flushed yet = just now
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return datetime.now(UTC) - when <= REPLY_WINDOW


def note_shipping_reply(order: Order, text: str) -> None:
    """Put the customer's words on a shipping order where the owner sees them (and gets a push)."""
    text = " ".join(text.split())[:200]
    if not text:
        return
    previous = order.status_reason or ""
    if previous.startswith(REPLY_PREFIX) and _recent_reply(order):
        order.status_reason = f"{previous} / {text}"[:255]  # several quick messages read as one
    else:
        order.status_reason = (REPLY_PREFIX + text)[:255]
    add_event(order, "customer_reply", "whatsapp", {"text": text})


def mark_reply_handled(order: Order) -> None:
    """The owner answered: the reply stays in the history but leaves 'Decides tú'."""
    if (order.status_reason or "").startswith(REPLY_PREFIX):
        order.status_reason = ("Atendido · " + order.status_reason[len(REPLY_PREFIX):])[:255]


async def handle_inbound(session: AsyncSession, inbound: InboundMessage) -> InboundResult:
    """Store a customer message and apply a confirmation/cancellation reply. Idempotent."""
    existing = await session.execute(select(Message.id).where(Message.external_id == inbound.wamid))
    if existing.scalar_one_or_none() is not None:
        return InboundResult(None, None)

    order = await _order_for(session, inbound)
    message = Message(
        order_id=order.id if order else None,
        phone=inbound.phone,
        direction=MessageDirection.INBOUND,
        body=inbound.text,
        external_id=inbound.wamid,
        status="received",
    )
    session.add(message)
    await session.flush()  # assigns message.id
    if order is None:
        return InboundResult(None, message)

    action = intent(inbound.text)
    # VALIDATED too: when the confirmation template failed, the customer may still answer "sí"
    # to a recap sent by hand; dispatch keeps the risk hold either way.
    waiting = order.status in (OrderStatus.AWAITING_CONFIRMATION, OrderStatus.VALIDATED)
    if waiting and action == "confirm":
        set_status(order, OrderStatus.CONFIRMED, "cliente confirmó por WhatsApp", "whatsapp")
        return InboundResult(order, message, ack="confirm")
    elif waiting and action == "cancel":
        set_status(order, OrderStatus.CANCELLED, "cliente canceló por WhatsApp", "whatsapp")
        return InboundResult(order, message, ack="cancel")
    else:
        add_event(order, "customer_message", "whatsapp", {"text": inbound.text[:500]})
        if order.status in SHIPPING:
            note_shipping_reply(order, inbound.text or f"[{inbound.kind}]")
        needs_reply = order.status in ASSISTED and inbound.kind == "text" and bool(inbound.text)
        return InboundResult(order, message, needs_reply)
    return InboundResult(order, message)


async def apply_status(session: AsyncSession, update: StatusUpdate) -> None:
    result = await session.execute(select(Message).where(Message.external_id == update.wamid))
    message = result.scalar_one_or_none()
    if message is None:
        return
    if update.status == "failed":
        message.status = "failed"
    elif STATUS_RANK.get(update.status, -1) > STATUS_RANK.get(message.status, -1):
        message.status = update.status
