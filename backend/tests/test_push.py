import pytest
from sqlalchemy import select

from app.config import Settings, get_settings
from app.main import app
from app.models import Order, OrderStatus, PushSubscription
from app.services import push
from app.services.orders import set_status
from app.services.push import generate_keys, needs_notification, notify_attention
from tests.test_whatsapp import make_order

PUB, PRIV = generate_keys()


def settings(**kw) -> Settings:
    return Settings(vapid_public_key=PUB, vapid_private_key=PRIV, **kw)


SUB = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}


def test_generated_keys_look_right():
    assert len(PUB) == 87 and len(PRIV) == 43  # 65 and 32 bytes, base64url without padding


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(push, "webpush", lambda **kw: calls.append(kw))
    return calls


async def attention_order(session_factory, status=OrderStatus.EXCEPTION):
    order_id = await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    async with session_factory() as s:
        from sqlalchemy.orm import selectinload

        order = (
            await s.execute(
                select(Order).where(Order.id == order_id).options(selectinload(Order.events))
            )
        ).scalar_one()
        set_status(order, status, "sin respuesta del cliente")
        s.add(PushSubscription(endpoint="e1", p256dh="k", auth="a"))
        await s.commit()
    return order_id


async def test_notify_once_per_arrival(session_factory, sent):
    await attention_order(session_factory)
    async with session_factory() as s:
        assert await notify_attention(s, settings()) == 1
    async with session_factory() as s:
        assert await notify_attention(s, settings()) == 0  # already told
    assert len(sent) == 1
    assert "necesita tu decisión" in sent[0]["data"]


async def test_notifies_again_after_returning_to_exception(session_factory, sent):
    order_id = await attention_order(session_factory)
    async with session_factory() as s:
        await notify_attention(s, settings())
    async with session_factory() as s:
        from sqlalchemy.orm import selectinload

        order = (await s.execute(select(Order).where(Order.id == order_id)
                                 .options(selectinload(Order.events)))).scalar_one()
        set_status(order, OrderStatus.CONFIRMED, "ok")
        set_status(order, OrderStatus.EXCEPTION, "otra vez")
        assert needs_notification(order)
        await s.commit()


async def test_dead_subscription_is_removed(session_factory, monkeypatch):
    from pywebpush import WebPushException

    class Resp:
        status_code = 410

    def boom(**kw):
        raise WebPushException("gone", response=Resp())

    monkeypatch.setattr(push, "webpush", boom)
    await attention_order(session_factory)
    async with session_factory() as s:
        await notify_attention(s, settings())
        assert (await s.execute(select(PushSubscription))).scalars().all() == []


async def test_no_keys_means_no_push(session_factory, sent):
    await attention_order(session_factory)
    async with session_factory() as s:
        await notify_attention(s, Settings())
    assert sent == []


async def test_subscribe_and_key_api(client, auth, session_factory):
    app.dependency_overrides[get_settings] = lambda: settings()
    assert (await client.get("/api/push/key", headers=auth)).json() == {"key": PUB}
    assert (await client.post("/api/push/subscribe", json=SUB, headers=auth)).status_code == 201
    assert (await client.post("/api/push/subscribe", json=SUB, headers=auth)).status_code == 201
    async with session_factory() as s:
        assert len((await s.execute(select(PushSubscription))).scalars().all()) == 1
    app.dependency_overrides[get_settings] = lambda: Settings()
    assert (await client.get("/api/push/key", headers=auth)).status_code == 503
    assert (await client.post("/api/push/subscribe", json=SUB)).status_code == 401
