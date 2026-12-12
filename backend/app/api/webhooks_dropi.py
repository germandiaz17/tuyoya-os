"""Dropi status-change webhook.

Dropi's docs do not describe the payload or any signature, so the body is never trusted: the
secret in the URL only proves the caller knows it, and a valid call just queues a shipment sweep
that re-reads the real state from Dropi. Fails closed while DROPI_WEBHOOK_SECRET is empty.
"""

import hmac
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query

from app.config import Settings, get_settings
from app.queue import JobQueue, get_queue

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/dropi", tags=["webhooks"])

# A burst of status changes collapses into one sweep: same job id bucket, a few seconds apart.
DEBOUNCE_SECONDS = 20


@router.post(
    "",
    status_code=202,
    summary="Receive Dropi status webhook",
    responses={
        401: {"description": "Invalid token"},
    },
)
async def receive(
    token: str = Query(default=""),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> dict[str, str]:
    """Queue a debounced sweep_shipments (job id dropi-webhook:<20 s bucket>); the body is ignored.

    Needs ?token= equal to DROPI_WEBHOOK_SECRET; fails closed while it is empty.
    """
    secret = settings.dropi_webhook_secret
    if not secret or not hmac.compare_digest(token.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="invalid token")
    # arq keeps a finished job's result for an hour, so a fixed id would swallow every later
    # webhook: a time bucket collapses a burst but lets the next one run.
    bucket = int(time.time() // DEBOUNCE_SECONDS)
    await queue.enqueue(
        "sweep_shipments", job_id=f"dropi-webhook:{bucket}", defer_seconds=DEBOUNCE_SECONDS
    )
    log.info("dropi webhook accepted; sweep queued")
    return {"status": "queued"}
