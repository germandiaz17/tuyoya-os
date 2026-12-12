"""Shopify order webhook (orders/create, orders/updated).

Why: new store orders enter TuyOS here; Shopify retries, so the endpoint must be idempotent.
Invariants:
- The HMAC signature is checked before anything is read; other topics are ignored.
- Each webhook id is processed once (WebhookReceipt); a repeat answers "duplicate".
- Test and cancelled orders are never enqueued; a Shopify cancel of an unshipped order cancels it.
- If enqueueing fails the receipt is deleted, so Shopify's retry is processed (no lost order).
- A Shopify update that changes contact data re-checks the rules, also from validated and
  awaiting_confirmation; the owner's edits (`tuyos_edit`) survive the update.
On failure: 401 on a bad signature; a malformed signed body answers 200 "ignored"; nothing stored.
Tests: tests/test_shopify_webhook.py
"""

import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import Order, OrderStatus, WebhookReceipt
from app.queue import JobQueue, get_queue
from app.services.orders import set_status, upsert_from_shopify
from app.services.review import facts_of, review
from app.services.shipments import apply_shipment, fulfillment_tracking, queue_notices
from app.services.shopify import parse_order, verify_hmac
from app.services.validation import Outcome, validate

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/shopify", tags=["webhooks"])

HANDLED_TOPICS = {"orders/create", "orders/updated"}
MAX_SHOPIFY_ID = 2**63 - 1  # orders.shopify_id is a BigInteger
# A Shopify cancellation cannot undo an order already in Dropi's hands or closed.
NOT_CANCELLABLE = (
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.DELIVERED,
    OrderStatus.RETURNING,
    OrderStatus.RETURNED,
    OrderStatus.CANCELLED,
    OrderStatus.TEST,
)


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

    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        parsed = parse_order(payload)
        if not 0 < parsed.shopify_id <= MAX_SHOPIFY_ID:
            raise ValueError("id out of range")
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        # Signed but unreadable: a retry would fail the same way, so do not keep the receipt.
        await session.rollback()
        log.warning("shopify webhook %s ignored: malformed body (%s)", x_shopify_webhook_id, exc)
        return {"status": "ignored"}

    order, created = await upsert_from_shopify(session, parsed, payload, settings.test_tags)
    notices: list[tuple[str, str]] = []
    tracking, carrier = fulfillment_tracking(payload)
    if tracking and tracking != order.tracking_code and order.status != OrderStatus.TEST:
        # Dropify wrote the guide into Shopify: the order left the warehouse.
        notices = apply_shipment(order, "GUIA GENERADA", tracking, carrier, source="shopify")

    cancelled = bool(payload.get("cancelled_at")) and order.status not in NOT_CANCELLABLE
    if cancelled:
        set_status(order, OrderStatus.CANCELLED, "cancelado en Shopify", source="shopify")

    data_changed = bool(not created and (order.events[-1].data or {}).get("changed"))
    revalidated = (
        data_changed
        and not cancelled
        and order.status in (OrderStatus.VALIDATED, OrderStatus.AWAITING_CONFIRMATION)
        and _data_is_invalid(order, settings)
    )
    if revalidated:
        # Shopify changed the contact data of an order we already moved on: check the rules again.
        review(order, settings, source="shopify")
    await session.commit()

    try:
        await queue_notices(queue, order, notices)
        await _enqueue_next(queue, order, created, x_shopify_topic, x_shopify_webhook_id)
    except Exception:
        # Nothing was queued: forget the delivery so Shopify's retry is processed, not "duplicate".
        await _forget_receipt(session, x_shopify_webhook_id)
        raise

    log.info("shopify %s %s -> order %s (%s)", x_shopify_topic, parsed.shopify_name, order.id,
             order.status)
    return {"status": "ok", "order_id": str(order.id)}


def _data_is_invalid(order: Order, settings: Settings) -> bool:
    """True when the rules no longer accept the order's data (R1/R2/R5)."""
    result = validate(
        facts_of(order), settings.blocked_zone_keys, settings.require_neighborhood
    )
    return result.outcome != Outcome.OK


async def _enqueue_next(
    queue: JobQueue, order: Order, created: bool, topic: str, webhook_id: str
) -> None:
    """Queue the step the order needs next (nothing for test, cancelled or shipped orders)."""
    if order.status == OrderStatus.RECEIVED and (created or topic == "orders/create"):
        # Also on a Shopify retry of orders/create: the first delivery may have stored the
        # order but not queued it (the job id keeps a double queue harmless).
        await queue.enqueue("process_new_order", order.id, job_id=f"process_new_order:{order.id}")
    elif not created and order.status in (OrderStatus.NEEDS_INFO, OrderStatus.EXCEPTION):
        # The data may have been fixed in Shopify: check the rules again.
        await queue.enqueue(
            "revalidate_order",
            order.id,
            webhook_id,
            job_id=f"revalidate_order:{order.id}:{webhook_id}",
        )


async def _forget_receipt(session: AsyncSession, webhook_id: str) -> None:
    """Delete the receipt of a delivery whose job could not be queued (best effort)."""
    if not webhook_id:
        return
    try:
        await session.execute(
            delete(WebhookReceipt).where(
                WebhookReceipt.source == "shopify", WebhookReceipt.delivery_id == webhook_id
            )
        )
        await session.commit()
    except Exception:
        log.exception("could not delete receipt %s; the requeue sweep will pick the order up",
                      webhook_id)
