import base64
import hashlib
import hmac
import json
import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["SHOPIFY_WEBHOOK_SECRET"] = "test-secret"
os.environ["ADMIN_PASSWORD"] = "pw-test"
os.environ["SECRET_KEY"] = "key-test"

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.auth import create_token  # noqa: E402
from app.db import Base, get_session  # noqa: E402
from app.main import app  # noqa: E402
from app.queue import get_queue  # noqa: E402

SECRET = "test-secret"


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple, str | None]] = []
        self.deferred: dict[str, int | None] = {}

    async def enqueue(
        self,
        function: str,
        *args: object,
        job_id: str | None = None,
        defer_seconds: int | None = None,
    ) -> None:
        self.jobs.append((function, args, job_id))
        if job_id:
            self.deferred[job_id] = defer_seconds


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
async def client(session_factory, queue):
    async def _session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_queue] = lambda: queue
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_token('key-test')}"}


def signed(payload: dict, topic: str = "orders/create", webhook_id: str = "wh-1"):
    body = json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    headers = {
        "X-Shopify-Hmac-Sha256": digest,
        "X-Shopify-Topic": topic,
        "X-Shopify-Webhook-Id": webhook_id,
        "Content-Type": "application/json",
    }
    return body, headers


@pytest.fixture(autouse=True)
def _fresh_carrier_scores():
    """The carrier scores are cached per process: no test sees another test's history."""
    from app.services import carriers

    carriers.reset_cache()
    yield
    carriers.reset_cache()
