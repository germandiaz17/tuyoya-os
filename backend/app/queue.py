"""Job queue (arq on Redis). The API only enqueues; the worker does the work.

Invariants:
- `job_id` makes enqueueing idempotent: the same job is never queued twice while it exists.
- The API and the worker are separate processes that share only the database and Redis.
Tests: tests/conftest.py (FakeQueue replaces ArqQueue)
"""

from typing import Protocol

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.config import get_settings


class JobQueue(Protocol):
    async def enqueue(
        self,
        function: str,
        *args: object,
        job_id: str | None = None,
        defer_seconds: int | None = None,
    ) -> None: ...


class ArqQueue:
    def __init__(self) -> None:
        self._pool: ArqRedis | None = None

    async def _get_pool(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
        return self._pool

    async def enqueue(
        self,
        function: str,
        *args: object,
        job_id: str | None = None,
        defer_seconds: int | None = None,
    ) -> None:
        pool = await self._get_pool()
        # job_id makes enqueueing idempotent: the same job is never queued twice.
        await pool.enqueue_job(function, *args, _job_id=job_id, _defer_by=defer_seconds)


_queue = ArqQueue()


def get_queue() -> JobQueue:
    return _queue
