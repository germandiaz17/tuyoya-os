from sqlalchemy.orm import selectinload

from app.models import Order, OrderStatus
from app.services.orders import add_event
from tests.test_whatsapp import make_order


async def _failed(session_factory, order_id, dropi_id=None):
    async with session_factory() as s:
        order = await s.get(
            Order, order_id, options=[selectinload(Order.events)])
        add_event(order, "dropi_create_failed", "system",
                  {"kind": "rejected", "error": "x", "detail": "ciudad no válida", "attempts": 1})
        order.dropi_order_id = dropi_id
        await s.commit()


async def test_retry_moves_exception_back_to_confirmed(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    await _failed(session_factory, order_id)
    r = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "confirmed"
    events = r.json()["events"]
    assert events[-2]["type"] == "status_changed" and events[-2]["data"]["to"] == "confirmed"
    assert events[-1]["data"]["action"] == "retry_dropi"


async def test_retry_refused_outside_exception(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    await _failed(session_factory, order_id)
    r = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert r.status_code == 409


async def test_retry_refused_with_dropi_id(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    await _failed(session_factory, order_id, dropi_id="900000001")
    r = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert r.status_code == 409 and "Dropi" in r.json()["detail"]


async def test_retry_refused_without_dropi_failure(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    r = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert r.status_code == 409


async def test_retry_refused_after_failure_was_already_retried(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    await _failed(session_factory, order_id)
    first = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert first.status_code == 200
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.status = OrderStatus.EXCEPTION  # an unrelated exception after the retry
        await s.commit()
    r = await client.post(f"/api/orders/{order_id}/retry-dropi", headers=auth)
    assert r.status_code == 409


async def test_retry_unknown_order(client, auth):
    assert (await client.post("/api/orders/9999/retry-dropi", headers=auth)).status_code == 404
