"""Send a customer notice template (novedad, dirección, guía, reparto...) for one order.

Shared by the panel (the owner sends by hand) and the worker (automatic notices when the
shipment status changes).
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Message, MessageDirection, Order
from app.services.orders import add_event
from app.services.templates import _BY_NAME, OWNER_NOTICES
from app.services.whatsapp import WhatsAppError, get_whatsapp


class NoticeError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def already_sent(order: Order, template: str) -> bool:
    return any(
        e.type == "notice_sent" and e.data.get("template") == template for e in order.events
    )


def recently_noticed(order: Order, template: str, minutes: int = 30) -> bool:
    """True if this template went to this order in the last `minutes` (guards double sends)."""
    since = datetime.now(UTC) - timedelta(minutes=minutes)
    for e in order.events:
        if e.type != "notice_sent" or e.data.get("template") != template:
            continue
        at = e.created_at
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        if at is None or at >= since:
            return True
    return False


async def send_notice(
    session: AsyncSession,
    settings: Settings,
    order: Order,
    template_name: str,
    reason: str = "",
    source: str = "owner",
) -> str:
    """Send it and record message + event (caller commits). Returns the WhatsApp message id."""
    if template_name not in OWNER_NOTICES:
        raise NoticeError(400, "plantilla no permitida")
    if not order.phone:
        raise NoticeError(409, "el pedido no tiene celular")
    template = _BY_NAME[template_name]
    reason = reason.strip()[:200]
    if "reason" in template.fields and not reason:
        raise NoticeError(422, "escribe el motivo de la novedad")
    if "tracking" in template.fields and not order.tracking_code:
        raise NoticeError(409, "el pedido aún no tiene guía")
    whatsapp = get_whatsapp()
    if not whatsapp.configured:
        raise NoticeError(503, "WhatsApp no está configurado")
    params = template.params(order, extra={"reason": reason})
    try:
        wamid = await whatsapp.send_template(
            order.phone, template.name, settings.whatsapp_template_language, params
        )
    except WhatsAppError as exc:
        add_event(order, "whatsapp_send_failed", source, {"error": str(exc)})
        raise NoticeError(502, f"WhatsApp: {exc}") from exc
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
    add_event(order, "notice_sent", source, {"template": template.name, "reason": reason})
    if source == "owner":
        from app.services.conversations import mark_reply_handled

        mark_reply_handled(order)
    return wamid
