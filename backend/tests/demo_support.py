"""Shared fixture for the demo-mode tests: DEMO_MODE on, zero secrets, no network."""

import pytest

from app import worker
from app.config import get_settings
from app.services import dropi, dropi_mcp, whatsapp


class NoRealMcp:
    """Stands in for the real Dropi MCP session: nothing connected."""

    configured = False

    async def call_tool(self, name, arguments):  # pragma: no cover - must never run
        raise AssertionError(f"the real Dropi MCP was called: {name}")

    async def list_tools(self):  # pragma: no cover
        raise AssertionError("the real Dropi MCP was called")


def _reset() -> None:
    get_settings.cache_clear()
    dropi.reset_clients()
    whatsapp.reset_client()


@pytest.fixture
def demo_env(monkeypatch, session_factory):
    import app.db as db

    monkeypatch.setenv("DEMO_MODE", "true")
    for key in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "ANTHROPIC_API_KEY",
                "DROPI_MCP_TOKEN", "DROPI_INTEGRATION_KEY", "SHOPIFY_CLIENT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(db, "SessionLocal", session_factory)
    monkeypatch.setattr(dropi_mcp, "_session", NoRealMcp())
    _reset()
    yield
    _reset()
