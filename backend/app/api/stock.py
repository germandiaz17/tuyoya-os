"""Stock thermometer API: days of supplier stock left per product, and a manual refresh.

Why: the owner pauses the Meta campaign in time; the panel shows the thermometer.
Invariants:
- Reading only assesses stored snapshots; refreshing only enqueues `stock_snapshot`.
- The refresh job id carries the minute, so double clicks collapse into one job.
Tests: tests/test_stock.py
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.queue import JobQueue, get_queue
from app.services import stock

router = APIRouter(prefix="/api/stock", tags=["stock"])


@router.get(
    "",
    summary="Get the stock thermometer",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def get_stock(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> dict:
    """Per product: supplier stock in Dropi, sales speed, days left, level and suggested action,
    worst first. Empty `taken_at` means no reading yet."""
    return await stock.assess(session, settings)


@router.post(
    "/refresh",
    summary="Queue a stock reading",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def refresh_stock(queue: JobQueue = Depends(get_queue)) -> dict[str, bool]:
    """Enqueue the stock_snapshot job (one per minute at most) and answer without waiting."""
    minute = f"{datetime.now(UTC):%Y%m%d%H%M}"
    await queue.enqueue("stock_snapshot", job_id=f"stock_snapshot:manual:{minute}")
    return {"queued": True}
