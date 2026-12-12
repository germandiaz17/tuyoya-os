"""Order actions shared by the panel API and the agent MCP tools (retry in Dropi, resend).

Why: the owner can act from the panel and, with his approval, from an agent (Duet); both must
run the same rules and leave the same trail, so the logic lives here once.
Invariants:
- Closed orders (delivered, returned, cancelled, test) and shipped ones refuse a resend.
- `retry_dropi` only works from EXCEPTION, without a Dropi id and after a `dropi_create_failed`.
- Who acted is always in the history: `owner_action` (source owner) or `agent_action` (source
  agente, with the agent's name).
- A failed message is retried at most through the same templates the panel can send.
On failure: `ActionError(status_code, detail)`; the API turns it into an HTTP error.
Tests: tests/test_order_actions.py, tests/test_agent_duet.py
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Message, MessageDirection, Order, OrderStatus
from app.queue import JobQueue
from app.services.conversations import CLOSED, SHIPPING
from app.services.notices import NoticeError, send_notice
from app.services.orders import add_event, set_status
from app.services.review import review
from app.services.templates import _BY_NAME, CONFIRMATION, MISSING_INFO, OWNER_NOTICES

RETRIED = "retried"  # a failed message the owner (or an agent) sent again


class ActionError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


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


def record_action(
    order: Order, action: str, agent: str | None, note: str = "", **extra: str
) -> None:
    """The signed trail of a manual action: owner from the panel, agent on his approval."""
    if agent:
        add_event(order, "agent_action", "agente",
                  {"agente": agent, "action": action, "note": note, **extra})
    else:
        add_event(order, "owner_action", "owner", {"action": action, "note": note, **extra})


def retry_dropi(order: Order, agent: str | None = None) -> None:
    """Put an order that Dropi refused back to confirmed so the worker creates it again.

    Caller commits. The worker asks Dropi first whether the order exists, so nothing duplicates.
    """
    if order.dropi_order_id:
        raise ActionError(409, "el pedido ya existe en Dropi")
    if order.status != OrderStatus.EXCEPTION or not failed_in_dropi(order):
        raise ActionError(409, "solo se reintenta un pedido en excepción por fallo en Dropi")
    if agent:
        set_status(order, OrderStatus.CONFIRMED,
                   f"reintento en Dropi aprobado por el dueño ({agent})", "agente")
    else:
        set_status(order, OrderStatus.CONFIRMED, "reintento en Dropi pedido por el dueño", "owner")
    record_action(order, "retry_dropi", agent)


async def resend_confirmation(
    session: AsyncSession,
    order: Order,
    settings: Settings,
    queue: JobQueue,
    agent: str | None = None,
    note: str = "",
) -> None:
    """Run the rules and queue the confirmation template again. Commits.

    Shipped or closed orders refuse (409); incomplete data refuses too and keeps the review.
    """
    if order.status in CLOSED or order.status in SHIPPING:
        raise ActionError(409, "el pedido ya no admite esta acción")
    source = "agente" if agent else "owner"
    if review(order, settings, source=source) != OrderStatus.VALIDATED:
        await session.commit()
        raise ActionError(409, f"datos incompletos o zona bloqueada: {order.status_reason}")
    record_action(order, "resend_confirmation", agent, note)
    await session.commit()
    tag = "a" if agent else "o"
    job_id = f"send_confirmation:{order.id}:{tag}{len(order.events)}"
    await queue.enqueue("send_confirmation", order.id, job_id=job_id)


def retriable(template: str | None) -> bool:
    """True if `retry_message` knows how to send this template again."""
    found = _BY_NAME.get(template or "")
    return template in OWNER_NOTICES or (
        found is not None and found.kind in (CONFIRMATION, MISSING_INFO)
    )


def failed_message(order: Order) -> Message | None:
    """The newest outbound message that failed and was not followed by one that went out."""
    found = None
    for message in order.messages:
        if message.direction != MessageDirection.OUTBOUND:
            continue
        found = message if message.status == "failed" else None
    return found


async def retry_message(
    session: AsyncSession,
    order: Order,
    settings: Settings,
    queue: JobQueue,
    agent: str | None = None,
) -> str:
    """Send again the failed WhatsApp message of an order (events and messages loaded). Commits.

    Owner notices go out again with the same template and reason; a confirmation or a request
    for missing data is queued again. Anything else needs a human. Returns what was done.
    """
    if order.status in CLOSED:
        raise ActionError(409, "el pedido ya no admite esta acción")
    message = failed_message(order)
    if message is None:
        raise ActionError(409, "el pedido no tiene mensajes fallidos por reintentar")
    template = _BY_NAME.get(message.template or "")
    source = "agente" if agent else "owner"
    if message.template in OWNER_NOTICES:
        reason = next(
            (str((e.data or {}).get("reason") or "") for e in reversed(order.events)
             if e.type == "notice_sent" and (e.data or {}).get("template") == message.template),
            "",
        )
        try:
            await send_notice(session, settings, order, message.template, reason, source=source)
        except NoticeError as exc:
            await session.commit()  # keeps a whatsapp_send_failed event, if any
            raise ActionError(exc.status_code, exc.detail) from exc
        done = f"aviso '{message.template}' enviado de nuevo"
    elif template is not None and template.kind == CONFIRMATION:
        await resend_confirmation(session, order, settings, queue, agent)
        done = "confirmación reenviada (en cola)"
    elif template is not None and template.kind == MISSING_INFO:
        if order.status != OrderStatus.NEEDS_INFO:
            raise ActionError(409, "el pedido ya no está esperando datos del cliente")
        await queue.enqueue(
            "send_missing_info", order.id,
            job_id=f"send_missing_info:{order.id}:{'a' if agent else 'o'}{len(order.events)}",
        )
        done = "solicitud de datos reenviada (en cola)"
    else:
        raise ActionError(
            409, "ese mensaje no se reintenta solo: respóndele al cliente desde el chat"
        )
    message.status = RETRIED
    record_action(order, "retry_message", agent, template=message.template or "")
    await session.commit()
    return done
