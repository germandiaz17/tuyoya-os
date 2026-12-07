"""Volver a responder: queue the assistant for a customer message nobody answered."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Message, MessageDirection, Order, OrderStatus
from app.services.orders import add_event
from tests.test_whatsapp import PHONE, make_order

URL = f"/api/conversations/{PHONE.lstrip('+')}/reanswer"


async def add_msg(session_factory, order_id, direction, body, hours_ago=0.0):
    async with session_factory() as s:
        when = datetime.now(UTC) - timedelta(hours=hours_ago)
        msg = Message(order_id=order_id, phone=PHONE, direction=direction, body=body,
                      status="received", created_at=when)
        s.add(msg)
        await s.commit()
        return msg.id


async def test_queues_the_assistant_for_an_unanswered_message(client, session_factory, auth, queue):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    await add_msg(session_factory, order_id, MessageDirection.OUTBOUND, "plantilla", 3)
    msg_id = await add_msg(session_factory, order_id, MessageDirection.INBOUND, "mi barrio es…", 1)
    res = await client.post(URL, headers=auth)
    assert res.status_code == 200 and res.json() == {"order_id": order_id, "message_id": msg_id}
    [(name, args, job_id)] = queue.jobs
    assert (name, args) == ("answer_customer", (order_id, msg_id))
    assert job_id.startswith(f"answer_customer:{msg_id}:re")


async def test_refuses_when_already_answered(client, session_factory, auth, queue):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    await add_msg(session_factory, order_id, MessageDirection.INBOUND, "hola", 2)
    await add_msg(session_factory, order_id, MessageDirection.OUTBOUND, "te respondí yo", 1)
    res = await client.post(URL, headers=auth)
    assert res.status_code == 409 and "respuesta" in res.json()["detail"]
    assert queue.jobs == []


async def test_refuses_when_the_assistant_answered(client, session_factory, auth, queue):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    msg_id = await add_msg(session_factory, order_id, MessageDirection.INBOUND, "hola", 1)
    async with session_factory() as s:
        query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
        order = (await s.execute(query)).scalar_one()
        add_event(order, "chat_answered", "assistant", {"message_id": msg_id})
        await s.commit()
    assert (await client.post(URL, headers=auth)).status_code == 409


async def test_refuses_outside_window_or_closed_orders(client, session_factory, auth, queue):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    await add_msg(session_factory, order_id, MessageDirection.INBOUND, "hola", 30)
    assert (await client.post(URL, headers=auth)).status_code == 409
    other = await make_order(session_factory, status=OrderStatus.DELIVERED, shopify_id=2)
    await add_msg(session_factory, other, MessageDirection.INBOUND, "gracias", 1)
    res = await client.post(URL, headers=auth)
    assert res.status_code == 409 and "estado" in res.json()["detail"]
    assert queue.jobs == []


async def test_404_without_order_or_message(client, session_factory, auth):
    assert (await client.post(URL, headers=auth)).status_code == 404
    await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    assert (await client.post(URL, headers=auth)).status_code == 404
