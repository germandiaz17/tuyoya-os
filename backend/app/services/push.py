"""Phone notifications (Web Push). Sent when an order needs a human decision."""

import asyncio
import json
import logging

from pywebpush import WebPushException, webpush
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import Order, OrderStatus, PushSubscription
from app.services.orders import add_event

log = logging.getLogger(__name__)

NOTIFY_STATUSES = (OrderStatus.EXCEPTION, OrderStatus.INCIDENT)
TITLES = {
    OrderStatus.EXCEPTION: "necesita tu decisión",
    OrderStatus.INCIDENT: "tiene una novedad",
}


def generate_keys() -> tuple[str, str]:
    """(public, private) VAPID keys, both base64url."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid

    vapid = Vapid()
    vapid.generate_keys()
    b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()  # noqa: E731
    public = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    private = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
    return b64(public), b64(private)


def _send_one(sub: PushSubscription, payload: dict, settings: Settings) -> int | None:
    """Blocking send. Returns the HTTP status on failure, None on success."""
    try:
        webpush(
            subscription_info={
                "endpoint": sub.endpoint,
                "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
            },
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": settings.vapid_subject},
        )
    except WebPushException as exc:
        status = getattr(exc.response, "status_code", None)
        log.warning("push failed (%s): %s", status, exc)
        return status or 0
    return None


async def send_push(session: AsyncSession, settings: Settings, payload: dict) -> int:
    """Send to every subscribed device; drop the ones that no longer exist. Returns delivered."""
    if not (settings.vapid_private_key and settings.vapid_public_key):
        return 0
    subs = list((await session.execute(select(PushSubscription))).scalars())
    delivered, gone = 0, []
    for sub in subs:
        failure = await asyncio.to_thread(_send_one, sub, payload, settings)
        if failure is None:
            delivered += 1
        elif failure in (404, 410):
            gone.append(sub.id)
    if gone:
        await session.execute(delete(PushSubscription).where(PushSubscription.id.in_(gone)))
    await session.commit()
    return delivered


# Shipping orders where a customer reply (new address, pickup at the office…) is worth a push.
REPLY_STATUSES = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.RETURNING,
)


def _marks(order: Order) -> tuple[int, int, int]:
    last_change = last_push = last_reply = -1
    for index, event in enumerate(order.events):
        if event.type == "status_changed" and event.data.get("to") == order.status.value:
            last_change = index
        elif event.type == "push_notified":
            last_push = index
        elif event.type == "customer_reply":
            last_reply = index
    return last_change, last_push, last_reply


def reply_is_news(order: Order) -> bool:
    """The customer answered on a shipping order and nobody was told yet."""
    _, last_push, last_reply = _marks(order)
    return order.status in REPLY_STATUSES and last_reply > last_push


def needs_notification(order: Order) -> bool:
    """True if it reached a notifiable status, or the customer replied, since the last push."""
    last_change, last_push, _ = _marks(order)
    if order.status in NOTIFY_STATUSES and last_change > last_push:
        return True
    return reply_is_news(order)


async def notify_attention(session: AsyncSession, settings: Settings) -> int:
    """Notify about orders that just became an exception or an incident."""
    query = (
        select(Order)
        .where(Order.status.in_(NOTIFY_STATUSES + REPLY_STATUSES))
        .options(selectinload(Order.events))
    )
    count = 0
    for order in (await session.execute(query)).scalars():
        if not needs_notification(order):
            continue
        if reply_is_news(order):
            reply = next(e for e in reversed(order.events) if e.type == "customer_reply")
            title = f"Pedido {order.shopify_name}: el cliente respondió"
            body = f"{order.customer_name}: {reply.data.get('text', '')}"
        else:
            title = f"Pedido {order.shopify_name} {TITLES[order.status]}"
            body = f"{order.customer_name}: {order.status_reason or ''}".strip(": ")
        payload = {"title": title, "body": body, "url": f"/pedidos?id={order.id}"}
        delivered = await send_push(session, settings, payload)
        add_event(order, "push_notified", "system", {"status": order.status.value, "to": delivered})
        count += 1
    await session.commit()
    return count
