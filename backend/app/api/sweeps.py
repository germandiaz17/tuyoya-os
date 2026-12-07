"""Shipment sweep API: last result and a manual run.

Why: the sweep also runs on a schedule; the panel can read it and trigger it by hand.
Invariants:
- Running only enqueues sweep_shipments and answers 202; the worker does the work.
Tests: tests/test_sweep.py
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Setting
from app.queue import JobQueue, get_queue

router = APIRouter(prefix="/api/sweeps", tags=["sweeps"])


@router.get(
    "/last",
    summary="Get the last sweep result",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def last_sweep(session: AsyncSession = Depends(get_session)) -> dict:
    """Result of the latest shipment sweep; an empty object if none has run."""
    row = await session.get(Setting, "last_sweep")
    return row.value if row else {}


@router.post(
    "/run",
    status_code=202,
    summary="Queue a shipment sweep",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def run_now(queue: JobQueue = Depends(get_queue)) -> dict[str, str]:
    """Enqueue the sweep_shipments job and answer 202 without waiting for it."""
    await queue.enqueue("sweep_shipments")
    return {"status": "queued"}
