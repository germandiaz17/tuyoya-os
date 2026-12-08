"""Backup health: last_backup.json written by the `backup` service -> health item and alert."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.config import Settings
from app.models import Setting
from app.services import health
from app.services.alerts import SETTING_KEY, TITLES
from app.services.health import _backup, check_health

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def write_status(tmp_path, hours_ago=2.0, ok=True, error="", size=5_300_000, base=NOW):
    moment = base - timedelta(hours=hours_ago)
    (tmp_path / "last_backup.json").write_text(
        json.dumps(
            {
                "time": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "file": "tuyoya-2026-12-07.dump",
                "size_bytes": size,
                "ok": ok,
                "error": error,
            }
        )
    )


def test_ok_recent(tmp_path):
    write_status(tmp_path, hours_ago=2)
    item = _backup(Settings(backup_dir=str(tmp_path)), NOW)
    assert item["key"] == "backup"
    assert item["status"] == "ok"
    assert item["detail"] == "Último respaldo hace 2 h · 5.3 MB"


def test_warn_when_folder_missing(tmp_path):
    item = _backup(Settings(backup_dir=str(tmp_path / "nope")), NOW)
    assert item["status"] == "warn"
    assert item["detail"] == "Sin respaldos todavía"


def test_warn_when_old(tmp_path):
    write_status(tmp_path, hours_ago=30)
    assert _backup(Settings(backup_dir=str(tmp_path)), NOW)["status"] == "warn"


def test_down_when_failed(tmp_path):
    write_status(tmp_path, hours_ago=1, ok=False, error="connection refused", size=0)
    item = _backup(Settings(backup_dir=str(tmp_path)), NOW)
    assert item["status"] == "down"
    assert "connection refused" in item["detail"]


def test_down_when_very_old(tmp_path):
    write_status(tmp_path, hours_ago=60)
    assert _backup(Settings(backup_dir=str(tmp_path)), NOW)["status"] == "down"


async def test_alert_key_raised_and_cleared(session_factory, tmp_path, monkeypatch):
    sent: list[dict] = []

    async def fake_send_push(session, settings, payload):
        sent.append(payload)
        return 1

    from app.services import push

    monkeypatch.setattr(push, "send_push", fake_send_push)
    settings = Settings(
        backup_dir=str(tmp_path), demo_mode=True, anthropic_api_key="k", dropi_mcp_token="t"
    )
    monkeypatch.setattr(health, "get_settings", lambda: settings)
    from app import db

    monkeypatch.setattr(db, "SessionLocal", session_factory)

    async def alerts() -> dict:
        async with session_factory() as s:
            row = (await s.execute(select(Setting).where(Setting.key == SETTING_KEY))).scalar()
            return dict(row.value) if row and row.value else {}

    real = datetime.now(UTC)
    write_status(tmp_path, ok=False, error="disk full", size=0, base=real)
    assert "backup" in (await check_health({})).split(",")
    assert "backup" in await alerts()
    assert any(p["title"] == TITLES["backup"] for p in sent)

    write_status(tmp_path, hours_ago=1, base=real)
    assert "backup" not in (await check_health({})).split(",")
    assert "backup" not in await alerts()

