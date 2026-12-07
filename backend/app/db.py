"""Database engine and session factory (SQLAlchemy async).

Why: one engine per process; the API and the worker build their sessions from `SessionLocal`.
Invariants:
- `expire_on_commit=False`: objects stay readable after commit (events are appended afterwards).
- The URL comes from Settings.database_url (Postgres in production, SQLite in tests).
Tests: tests/conftest.py (sets DATABASE_URL to in-memory SQLite and builds `session_factory`)
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
