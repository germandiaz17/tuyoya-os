import httpx
from sqlalchemy import select

from app.config import Settings
from app.models import Message, MessageDirection
from app.services import whatsapp
from app.services.demo_whatsapp import (
    DEMO_WAMID_PREFIX,
    DemoWhatsApp,
    mark_read,
    settle_messages,
)
from app.services.whatsapp import WhatsAppClient
from tests.demo_support import demo_env  # noqa: F401

PHONE = "+573000000101"


def test_get_whatsapp_picks_the_simulator_only_in_demo(demo_env, monkeypatch):  # noqa: F811
    assert type(whatsapp.get_whatsapp()) is DemoWhatsApp
    monkeypatch.setenv("DEMO_MODE", "false")
    from app.config import get_settings

    get_settings.cache_clear()
    whatsapp.reset_client()
    assert type(whatsapp.get_whatsapp()) is WhatsAppClient


async def test_send_never_touches_the_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    settings = Settings(_env_file=None, demo_mode=True, whatsapp_token="real-looking-token",
                        whatsapp_phone_number_id="123")
    client = DemoWhatsApp(settings)
    assert client.configured is True
    wamid = await client.send_template(PHONE, "confirmacion_pedido", "es", ["Laura"])
    text_id = await client.send_text(PHONE, "hola")
    assert wamid.startswith(DEMO_WAMID_PREFIX) and text_id.startswith(DEMO_WAMID_PREFIX)
    assert wamid != text_id and len(client.sent) == 2
    assert client.sent[0]["template"]["name"] == "confirmacion_pedido"


async def test_unconfigured_client_is_still_configured_in_demo():
    assert DemoWhatsApp(Settings(_env_file=None, demo_mode=True)).configured is True


async def test_settle_and_read(session_factory):
    async with session_factory() as s:
        for wamid, direction in (
            (DEMO_WAMID_PREFIX + "a", MessageDirection.OUTBOUND),
            ("wamid.REAL.b", MessageDirection.OUTBOUND),
            (DEMO_WAMID_PREFIX + "in.c", MessageDirection.INBOUND),
        ):
            s.add(Message(phone=PHONE, direction=direction, body="x", external_id=wamid,
                          status="sent"))
        await s.commit()
        assert await settle_messages(s) == 1
        await s.commit()
        status = {m.external_id: m.status for m in (await s.execute(select(Message))).scalars()}
        assert status == {DEMO_WAMID_PREFIX + "a": "delivered", "wamid.REAL.b": "sent",
                          DEMO_WAMID_PREFIX + "in.c": "sent"}
        assert await mark_read(s, PHONE) == 1
        assert await mark_read(s, "+573000000999") == 0
        await s.commit()
        assert (await s.execute(
            select(Message.status).where(Message.external_id == DEMO_WAMID_PREFIX + "a")
        )).scalar() == "read"
