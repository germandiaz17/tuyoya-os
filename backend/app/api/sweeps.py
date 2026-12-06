from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Setting
from app.queue import JobQueue, get_queue

router = APIRouter(prefix="/api/sweeps", tags=["sweeps"])


@router.get("/last")
async def last_sweep(session: AsyncSession = Depends(get_session)) -> dict:
    row = await session.get(Setting, "last_sweep")
    return row.value if row else {}


@router.post("/run", status_code=202)
async def run_now(queue: JobQueue = Depends(get_queue)) -> dict[str, str]:
    await queue.enqueue("sweep_shipments")
    return {"status": "queued"}
