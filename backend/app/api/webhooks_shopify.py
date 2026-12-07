"""Shopify order webhook (orders/create, orders/updated).

Why: new store orders enter TuyOS here; Shopify retries, so the endpoint must be idempotent.
Invariants:
- The HMAC signature is checked before anything is read; other topics are ignored.
- Each webhook id is processed once (WebhookReceipt); a repeat answers "duplicate".
- Test orders are never enqueued.
On failure: 401 on a bad signature; nothing is stored.
Tests: tests/test_shopify_webhook.py
"""

import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import OrderStatus, WebhookReceipt
from app.queue import JobQueue, get_queue
from app.services.orders import upsert_from_shopify
from app.services.shipments import apply_shipment, fulfillment_tracking, queue_notices
from app.services.shopify import parse_order, verify_hmac

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/shopify", tags=["webhooks"])

HANDLED_TOPICS = {"orders/create", "orders/updated"}


@router.post(
    "",
    status_code=200,
    summary="Receive Shopify order webhook",
    responses={
        401: {"description": "Invalid signature"},
    },
)
async def shopify_webhook(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(default=None),
    x_shopify_topic: str = Header(default=""),
    x_shopify_webhook_id: str = Header(default=""),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> dict[str, str]:
    """Verify the HMAC signature and process each webhook id once (orders/create, orders/updated).

    Upserts the order, applies any shipment guide and queues process_new_order or
    revalidate_order.
    """
    raw = await request.body()
    if not verify_hmac(raw, x_shopify_hmac_sha256, settings.shopify_webhook_secret):
        raise HTTPException(status_code=401, detail="invalid signature")

    if x_shopify_topic not in HANDLED_TOPICS:
        return {"status": "ignored"}

    # Idempotency: Shopify retries deliveries; each webhook id is processed once.
    if x_shopify_webhook_id:
        session.add(
            WebhookReceipt(
                source="shopify", delivery_id=x_shopify_webhook_id, topic=x_shopify_topic
            )
        )
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            return {"status": "duplicate"}

    payload = json.loads(raw)
    parsed = parse_order(payload)
    order, created = await upsert_from_shopify(session, parsed, payload, settings.test_tags)
    notices: list[tuple[str, str]] = []
    tracking, carrier = fulfillment_tracking(payload)
    if tracking and tracking != order.tracking_code and order.status != OrderStatus.TEST:
        # Dropify wrote the guide into Shopify: the order left the warehouse.
        notices = apply_shipment(order, "GUIA GENERADA", tracking, carrier, source="shopify")
    await session.commit()
    await queue_notices(queue, order, notices)

    if created and order.status != OrderStatus.TEST:
        await queue.enqueue("process_new_order", order.id, job_id=f"process_new_order:{order.id}")
    elif not created and order.status in (OrderStatus.NEEDS_INFO, OrderStatus.EXCEPTION):
        # The data may have been fixed in Shopify: check the rules again.
        await queue.enqueue(
            "revalidate_order",
            order.id,
            x_shopify_webhook_id,
            job_id=f"revalidate_order:{order.id}:{x_shopify_webhook_id}",
        )

    log.info("shopify %s %s -> order %s (%s)", x_shopify_topic, parsed.shopify_name, order.id,
             order.status)
    return {"status": "ok", "order_id": str(order.id)}
