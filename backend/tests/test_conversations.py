from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.main import app
from app.models import Message, MessageDirection
from app.services.whatsapp import WhatsAppError, get_whatsapp
from tests.test_whatsapp import PHONE, make_order

PHONE_NOPLUS = PHONE.lstrip("+")


class FakeWA:
    configured = True

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_text(self, to, body):
        if self.fail:
            raise WhatsAppError("boom")
        self.sent.append((to, body))
        return "wamid.TEXT"


async def add_msg(session_factory, direction, body, hours_ago=0.0, phone=PHONE, read=False):
    async with session_factory() as s:
        when = datetime.now(UTC) - timedelta(hours=hours_ago)
        s.add(Message(phone=phone, direction=direction, body=body, status="received",
                      created_at=when, read_at=when if read else None))
        await s.commit()


async def test_list_orders_by_last_message_with_unread(client, session_factory, auth):
    await make_order(session_factory)
    await add_msg(session_factory, MessageDirection.OUTBOUND, "plantilla", 3)
    await add_msg(session_factory, MessageDirection.INBOUND, "Sí, confirmo", 2)
    await add_msg(session_factory, MessageDirection.INBOUND, "otra", 1, phone="+573009998877")
    items = (await client.get("/api/conversations", headers=auth)).json()
    assert [i["phone"] for i in items] == ["+573009998877", PHONE]
    mine = items[1]
    assert (mine["unread"], mine["customer_name"], mine["order_status"]) == (
        1, "Ana Pérez", "awaiting_confirmation")
    unread = (await client.get("/api/conversations?unread_only=true", headers=auth)).json()
    assert len(unread) == 2


async def test_thread_read_and_window(client, session_factory, auth):
    await make_order(session_factory)
    await add_msg(session_factory, MessageDirection.INBOUND, "hola", 2)
    thread = (await client.get(f"/api/conversations/{PHONE_NOPLUS}", headers=auth)).json()
    assert thread["window_open"] is True and thread["messages"][0]["body"] == "hola"
    assert thread["orders"][0]["name"] == "#1"
    marked = await client.post(f"/api/conversations/{PHONE_NOPLUS}/read", headers=auth)
    assert marked.json() == {"marked": 1}
    assert (await client.post(f"/api/conversations/{PHONE_NOPLUS}/read", headers=auth)).json() == {
        "marked": 0}
    assert (await client.get("/api/conversations/573000000000", headers=auth)).status_code == 404


async def test_send_reply_inside_window(client, session_factory, auth):
    await make_order(session_factory)
    await add_msg(session_factory, MessageDirection.INBOUND, "hola", 2)
    fake = FakeWA()
    app.dependency_overrides[get_whatsapp] = lambda: fake
    r = await client.post(f"/api/conversations/{PHONE_NOPLUS}/messages",
                          json={"text": "Con gusto"}, headers=auth)
    assert r.status_code == 201
    assert fake.sent == [(PHONE, "Con gusto")]
    async with session_factory() as s:
        sent = (await s.execute(select(Message).where(Message.external_id == "wamid.TEXT"))
                ).scalar_one()
        assert sent.order_id is not None and sent.direction == MessageDirection.OUTBOUND


async def test_send_blocked_outside_window_or_unconfigured(client, session_factory, auth):
    await add_msg(session_factory, MessageDirection.INBOUND, "viejo", 30)
    fake = FakeWA()
    app.dependency_overrides[get_whatsapp] = lambda: fake
    url = f"/api/conversations/{PHONE_NOPLUS}/messages"
    assert (await client.post(url, json={"text": "x"}, headers=auth)).status_code == 409
    assert fake.sent == []

    class Off(FakeWA):
        configured = False

    app.dependency_overrides[get_whatsapp] = lambda: Off()
    assert (await client.post(url, json={"text": "x"}, headers=auth)).status_code == 503


async def test_send_failure_is_502_and_requires_login(client, session_factory, auth):
    await add_msg(session_factory, MessageDirection.INBOUND, "hola", 1)
    app.dependency_overrides[get_whatsapp] = lambda: FakeWA(fail=True)
    url = f"/api/conversations/{PHONE_NOPLUS}/messages"
    assert (await client.post(url, json={"text": "x"}, headers=auth)).status_code == 502
    assert (await client.get("/api/conversations")).status_code == 401


async def test_button_reply_goes_to_the_order_it_answers(session_factory):
    """Lucy case: 3 open orders; she confirmed the newest, then pressed Cancel on the first."""
    from app.models import Order, OrderStatus
    from app.services.conversations import handle_inbound
    from app.services.whatsapp import InboundMessage

    first = await make_order(session_factory, shopify_id=1)
    newest = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    async with session_factory() as s:
        s.add(Message(order_id=first, phone=PHONE, direction=MessageDirection.OUTBOUND,
                      body="¿Confirmas?", external_id="wamid.T1", status="read"))
        await s.commit()
    async with session_factory() as s:
        result = await handle_inbound(
            s, InboundMessage("wamid.IN1", PHONE, "Cancelar pedido", "button", "wamid.T1"))
        await s.commit()
        assert result.order.id == first and result.ack == "cancel"
    async with session_factory() as s:
        assert (await s.get(Order, first)).status == OrderStatus.CANCELLED
        assert (await s.get(Order, newest)).status == OrderStatus.CONFIRMED


async def test_confirm_text_goes_to_order_waiting_confirmation(session_factory):
    from app.models import Order, OrderStatus
    from app.services.conversations import handle_inbound
    from app.services.whatsapp import InboundMessage

    waiting = await make_order(session_factory, shopify_id=1)
    await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    async with session_factory() as s:
        result = await handle_inbound(s, InboundMessage("wamid.IN2", PHONE, "Sí, confirmo", "text"))
        await s.commit()
        assert result.order.id == waiting and result.ack == "confirm"
    async with session_factory() as s:
        assert (await s.get(Order, waiting)).status == OrderStatus.CONFIRMED
