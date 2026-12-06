"""Integration alerts: stored, pushed at most every 6 hours, listed, cleared."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Setting
from app.services import alerts
from app.services.alerts import clear_alert, list_alerts, raise_alert


@pytest.fixture
def pushes(monkeypatch):
    sent: list[dict] = []

    async def fake_send_push(session, settings, payload):
        sent.append(payload)
        return 1

    from app.services import push

    monkeypatch.setattr(push, "send_push", fake_send_push)
    return sent


async def stored(session_factory) -> dict:
    async with session_factory() as s:
        row = (await s.execute(select(Setting).where(Setting.key == "integration_alerts"))).scalar()
        return dict(row.value) if row else {}


async def test_raise_alert_saves_and_pushes_once(session_factory, pushes):
    assert await raise_alert("dropi", "Sesión caída", session_factory=session_factory) is True
    assert await raise_alert("dropi", "Sesión caída", session_factory=session_factory) is False
    assert pushes == [
        {"title": "Dropi desconectado", "body": "Sesión caída", "url": "/integraciones"}
    ]
    entry = (await stored(session_factory))["dropi"]
    assert entry["message"] == "Sesión caída" and entry["at"] and entry["pushed_at"]


async def test_push_repeats_after_six_hours(session_factory, pushes, monkeypatch):
    await raise_alert("dropi", "uno", session_factory=session_factory)
    later = datetime.now(UTC) + timedelta(hours=6, minutes=1)
    monkeypatch.setattr(alerts, "_now", lambda: later)
    assert await raise_alert("dropi", "dos", session_factory=session_factory) is True
    assert [p["body"] for p in pushes] == ["uno", "dos"]
    entry = (await stored(session_factory))["dropi"]
    assert entry["message"] == "dos" and entry["pushed_at"] == later.isoformat()


async def test_body_is_capped_and_failures_never_raise(session_factory, pushes):
    await raise_alert("dropi", "x" * 300, session_factory=session_factory)
    assert len(pushes[0]["body"]) == 140

    def broken():
        raise RuntimeError("db down")

    assert await raise_alert("dropi", "x", session_factory=broken) is False
    await clear_alert("dropi", session_factory=broken)  # must not raise either


async def test_list_and_clear(session_factory, pushes):
    async with session_factory() as s:
        assert await list_alerts(s) == []
    await raise_alert("dropi", "Sesión caída", session_factory=session_factory)
    async with session_factory() as s:
        [item] = await list_alerts(s)
    assert item["key"] == "dropi" and item["level"] == "error"
    assert item["message"] == "Sesión caída" and item["action_url"] == "/integraciones"
    assert item["at"]
    await clear_alert("dropi", session_factory=session_factory)
    await clear_alert("dropi", session_factory=session_factory)  # idempotent
    async with session_factory() as s:
        assert await list_alerts(s) == []


async def test_dead_refresh_raises_the_alert(session_factory, pushes):
    from app.config import Settings
    from app.services.mcp_oauth import McpOAuth, McpOAuthError

    oauth = McpOAuth(Settings(public_base_url="https://x.test"), session_factory)
    await oauth.save({"tokens": {"access_token": "a", "expires_at": 1.0}})  # no refresh token
    with pytest.raises(McpOAuthError):
        await oauth.refresh(force=True)
    entry = (await stored(session_factory))["dropi"]
    assert "venció" in entry["message"]
    assert pushes and pushes[0]["url"] == "/integraciones"
    await oauth.disconnect()  # disconnecting by hand clears it
    assert "dropi" not in await stored(session_factory)
