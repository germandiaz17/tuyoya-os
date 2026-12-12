"""Safety net for orders that were stored but never queued.

Why: the Shopify webhook commits the order and then enqueues `process_new_order`; a Redis
outage in between would leave the order in RECEIVED for ever, with no alert.
Invariants:
- Only non-test orders in RECEIVED for more than `MIN_AGE_MINUTES` are queued again.
- `process_new_order` skips an order that is no longer RECEIVED, so a double queue is harmless.
Tests: tests/test_qa_ingest.py
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Order, OrderStatus
from app.queue import JobQueue, get_queue

log = logging.getLogger(__name__)

MIN_AGE_MINUTES = 5


async def requeue_received(ctx: dict, queue: JobQueue | None = None) -> int:
    """Queue `process_new_order` again for orders stuck in RECEIVED. Returns how many.

    The job id carries a 10-minute bucket: one retry per window, never a flood, and not
    blocked by the result arq keeps of the first (lost) attempt.
    """
    queue = queue or get_queue()
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=MIN_AGE_MINUTES)
    bucket = int(now.timestamp() // 600)
    async with SessionLocal() as session:
        query = select(Order.id).where(
            Order.status == OrderStatus.RECEIVED,
            Order.is_test.is_(False),
            Order.created_at < cutoff,
        )
        ids = list((await session.execute(query)).scalars())
    for order_id in ids:
        await queue.enqueue(
            "process_new_order", order_id, job_id=f"process_new_order:{order_id}:rq{bucket}"
        )
    if ids:
        log.warning("requeued %d order(s) stuck in received: %s", len(ids), ids)
    return len(ids)
