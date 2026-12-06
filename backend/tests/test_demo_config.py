from app.config import Settings


def clean_env(monkeypatch):
    for key in ("ADMIN_PASSWORD", "SECRET_KEY", "DEMO_MODE", "SYNC_AUTO_NOTICES",
                "REPLY_DEBOUNCE_SECONDS", "DEMO_SEED_ON_START"):
        monkeypatch.delenv(key, raising=False)


def test_demo_defaults(monkeypatch):
    clean_env(monkeypatch)
    s = Settings(_env_file=None, demo_mode=True)
    assert s.admin_password == "demo" and s.demo_password_hint == "demo"
    assert len(s.secret_key) == 64
    assert s.sync_auto_notices is True
    assert s.reply_debounce_seconds == 2
    assert s.demo_seed_on_start is True
    assert Settings(_env_file=None, demo_mode=True).secret_key != s.secret_key  # per process


def test_demo_never_overrides_the_env(monkeypatch):
    clean_env(monkeypatch)
    monkeypatch.setenv("ADMIN_PASSWORD", "mine")
    monkeypatch.setenv("SECRET_KEY", "fixed-key")
    monkeypatch.setenv("SYNC_AUTO_NOTICES", "false")
    monkeypatch.setenv("REPLY_DEBOUNCE_SECONDS", "12")
    s = Settings(_env_file=None, demo_mode=True)
    assert (s.admin_password, s.secret_key) == ("mine", "fixed-key")
    assert s.sync_auto_notices is False and s.reply_debounce_seconds == 12
    assert s.demo_password_hint is None


def test_demo_off_changes_nothing(monkeypatch):
    clean_env(monkeypatch)
    off = Settings(_env_file=None)
    assert off.demo_mode is False
    assert off.admin_password == "" and off.secret_key == ""
    assert off.sync_auto_notices is False and off.reply_debounce_seconds == 12
    assert off.demo_password_hint is None
    explicit = Settings(_env_file=None, demo_mode=False)
    assert explicit.model_dump() == off.model_dump()
