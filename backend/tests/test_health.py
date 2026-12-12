"""Integration health: detection, alert raised once and cleared, and the endpoint."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import Settings, get_settings
from app.main import app
from app.models import Message, MessageDirection, Order, OrderEvent, Setting, WebhookReceipt
from app.services import health
from app.services.health import check_health, check_integrations

CREDIT = (
    "BadRequestError: Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)


def make_settings(**kw) -> Settings:
    base = dict(
        anthropic_api_key="sk-test",
        whatsapp_token="t",
        whatsapp_phone_number_id="123",
        shopify_shop_domain="x.myshopify.com",
        shopify_client_id="id",
        shopify_client_secret="sec",
        dropi_mcp_token="tok",
        demo_mode=False,
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def pushes(monkeypatch):
    sent: list[dict] = []

    async def fake_send_push(session, settings, payload):
        sent.append(payload)
        return 1

    from app.services import push

    monkeypatch.setattr(push, "send_push", fake_send_push)
    return sent


async def add_order(session_factory) -> int:
    async with session_factory() as s:
        order = Order(shopify_id=1, shopify_name="#1")
        s.add(order)
        await s.commit()
        return order.id


async def add_event(session_factory, order_id, type_, data=None, ago=timedelta(minutes=5)):
    async with session_factory() as s:
        s.add(
            OrderEvent(
                order_id=order_id,
                type=type_,
                source="system",
                data=data or {},
                created_at=datetime.now(UTC) - ago,
            )
        )
        await s.commit()


async def by_key(session_factory, settings) -> dict:
    async with session_factory() as s:
        return {i["key"]: i for i in await check_integrations(s, settings)}


async def test_all_ok_by_default(session_factory):
    async with session_factory() as s:
        s.add(WebhookReceipt(source="shopify", delivery_id="a", topic="orders/create"))
        await s.commit()
    items = await by_key(session_factory, make_settings())
    assert [i["key"] for i in items.values()] == [
        "dropi", "whatsapp", "anthropic", "shopify", "meta_ads", "backup",
    ]
    # No backup folder in tests: that one is a warning, the integrations are ok.
    assert items["backup"]["status"] == "warn"
    # Meta is not configured in tests: a warning too.
    assert items["meta_ads"]["status"] == "warn"
    assert {i["status"] for k, i in items.items() if k not in ("backup", "meta_ads")} == {"ok"}
    assert all(i["detail"] and i["checked_at"] for i in items.values())


async def test_backup_is_simulated_ok_in_demo_mode(session_factory):
    items = await by_key(session_factory, make_settings(demo_mode=True))
    assert items["backup"]["status"] == "ok"
    assert "Simulado" in items["backup"]["detail"]


async def test_anthropic_credit_failure_is_down(session_factory):
    oid = await add_order(session_factory)
    await add_event(session_factory, oid, "assistant_failed", {"error": CREDIT})
    item = (await by_key(session_factory, make_settings()))["anthropic"]
    assert item["status"] == "down"
    assert item["detail"] == "Sin crédito en la API de Anthropic: recarga en la Console"


async def test_anthropic_recovers_after_an_answer_or_old_failure(session_factory):
    oid = await add_order(session_factory)
    old = timedelta(minutes=30)
    await add_event(session_factory, oid, "assistant_failed", {"error": CREDIT}, old)
    await add_event(session_factory, oid, "chat_answered", {}, timedelta(minutes=5))
    assert (await by_key(session_factory, make_settings()))["anthropic"]["status"] == "ok"
    oid2 = await add_order_2(session_factory)
    long_ago = timedelta(hours=3)
    await add_event(session_factory, oid2, "assistant_failed", {"error": CREDIT}, long_ago)
    assert (await by_key(session_factory, make_settings()))["anthropic"]["status"] == "ok"


async def add_order_2(session_factory) -> int:
    async with session_factory() as s:
        order = Order(shopify_id=2, shopify_name="#2")
        s.add(order)
        await s.commit()
        return order.id


async def test_anthropic_without_key_warns(session_factory):
    item = (await by_key(session_factory, make_settings(anthropic_api_key="")))["anthropic"]
    assert item["status"] == "warn"


async def test_whatsapp_failed_sends(session_factory):
    async with session_factory() as s:
        for n in range(2):
            s.add(
                Message(
                    phone="+573001112233",
                    direction=MessageDirection.OUTBOUND,
                    status="failed",
                    external_id=f"w{n}",
                )
            )
        await s.commit()
    assert (await by_key(session_factory, make_settings()))["whatsapp"]["status"] == "down"
    unset = await by_key(session_factory, make_settings(whatsapp_token=""))
    assert unset["whatsapp"]["status"] == "down"


async def test_dropi_not_connected_and_alert(session_factory):
    items = await by_key(session_factory, make_settings(dropi_mcp_token=""))
    assert items["dropi"]["status"] == "down"
    items = await by_key(session_factory, make_settings())
    assert items["dropi"]["status"] == "ok"
    async with session_factory() as s:
        s.add(Setting(key="integration_alerts", value={"dropi": {"message": "sesión vencida"}}))
        await s.commit()
    assert (await by_key(session_factory, make_settings()))["dropi"]["status"] == "down"


async def test_check_health_raises_once_and_clears(session_factory, pushes, monkeypatch):
    from app import db

    monkeypatch.setattr(db, "SessionLocal", session_factory)
    monkeypatch.setattr(health, "get_settings", lambda: make_settings())
    oid = await add_order(session_factory)
    await add_event(session_factory, oid, "assistant_failed", {"error": CREDIT})

    assert "anthropic" in await check_health({})
    assert "anthropic" in await check_health({})
    assert len(pushes) == 1
    assert pushes[0]["body"] == "Sin crédito en la API de Anthropic: recarga en la Console"

    async def alerts() -> dict:
        async with session_factory() as s:
            row = (
                await s.execute(select(Setting).where(Setting.key == "integration_alerts"))
            ).scalar()
            return dict(row.value) if row else {}

    assert "assistant" in await alerts()
    await add_event(session_factory, oid, "chat_answered", {}, timedelta(seconds=0))
    assert "anthropic" not in await check_health({})
    assert "assistant" not in await alerts()


async def test_endpoint_lists_health(client, auth):
    app.dependency_overrides[get_settings] = lambda: make_settings()
    try:
        r = await client.get("/api/integrations/health", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert [i["key"] for i in body] == [
            "dropi", "whatsapp", "anthropic", "shopify", "meta_ads", "backup",
        ]
        assert {"key", "name", "status", "detail", "checked_at"} <= set(body[0])
        assert (await client.get("/api/integrations/health")).status_code == 401
    finally:
        app.dependency_overrides.pop(get_settings, None)
