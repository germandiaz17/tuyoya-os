"""WhatsApp webhook: Meta's verification handshake and inbound messages and statuses.

Why: customer replies and delivery receipts arrive here and drive the assistant.
Invariants:
- The X-Hub-Signature-256 HMAC is checked before the body is parsed.
- The assistant answers after a debounce, so quick consecutive messages are read together.
On failure: 401 on a bad signature, 403 on a failed verification handshake.
Tests: tests/test_whatsapp.py
"""

import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.queue import JobQueue, get_queue
from app.services.conversations import apply_status, handle_inbound
from app.services.whatsapp import parse_webhook, verify_signature

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/whatsapp", tags=["webhooks"])


@router.get(
    "",
    summary="Verify WhatsApp webhook",
    responses={
        403: {"description": "Verification failed"},
    },
)
async def verify(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
    settings: Settings = Depends(get_settings),
) -> PlainTextResponse:
    """Meta calls this once when the webhook URL is registered.

    Echoes hub.challenge when hub.verify_token matches WHATSAPP_VERIFY_TOKEN.
    """
    token = settings.whatsapp_verify_token
    if hub_mode == "subscribe" and token and hub_verify_token == token:
        return PlainTextResponse(hub_challenge)
    raise HTTPException(status_code=403, detail="verification failed")


@router.post(
    "",
    status_code=200,
    summary="Receive WhatsApp events",
    responses={
        401: {"description": "Invalid signature"},
    },
)
async def receive(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> dict[str, str]:
    """Verify X-Hub-Signature-256, store inbound messages and delivery statuses.

    Queues answer_customer (after a short debounce) and send_ack jobs.
    """
    raw = await request.body()
    if not verify_signature(raw, x_hub_signature_256, settings.whatsapp_app_secret):
        raise HTTPException(status_code=401, detail="invalid signature")

    messages, statuses = parse_webhook(json.loads(raw))
    to_answer: list[tuple[int, int]] = []
    to_ack: list[tuple[int, str]] = []
    for inbound in messages:
        result = await handle_inbound(session, inbound)
        if result.needs_reply and result.order and result.message:
            to_answer.append((result.order.id, result.message.id))
        if result.ack and result.order:
            to_ack.append((result.order.id, result.ack))
    for update in statuses:
        await apply_status(session, update)
    await session.commit()
    # The assistant answers after a short pause, so quick consecutive messages are read together.
    for order_id, message_id in to_answer:
        await queue.enqueue(
            "answer_customer",
            order_id,
            message_id,
            job_id=f"answer_customer:{message_id}",
            defer_seconds=settings.reply_debounce_seconds,
        )
    for order_id, kind in to_ack:
        await queue.enqueue("send_ack", order_id, kind, job_id=f"send_ack:{order_id}:{kind}")
    log.info("whatsapp webhook: %d messages, %d statuses", len(messages), len(statuses))
    return {"status": "ok"}
