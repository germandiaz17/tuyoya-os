from app.models import Order, OrderStatus
from tests.test_whatsapp import make_order


async def test_summary_counts_and_attention(client, session_factory, auth):
    await make_order(session_factory, status=OrderStatus.EXCEPTION, shopify_id=1)
    await make_order(session_factory, status=OrderStatus.NEEDS_INFO, shopify_id=2)
    await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=3)
    data = (await client.get("/api/orders/summary", headers=auth)).json()
    assert data["counts"] == {"exception": 1, "needs_info": 1, "confirmed": 1}
    assert {o["status"] for o in data["attention"]} == {"exception", "needs_info"}


async def test_confirm_from_exception(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    r = await client.post(f"/api/orders/{order_id}/actions",
                          json={"action": "confirm", "note": "confirmó por llamada"}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "confirmed"
    assert "owner_action" in [e["type"] for e in r.json()["events"]]


async def test_confirm_refused_when_data_incomplete(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    async with session_factory() as s:
        (await s.get(Order, order_id)).address1 = ""
        await s.commit()
    r = await client.post(f"/api/orders/{order_id}/actions", json={"action": "confirm"},
                          headers=auth)
    assert r.status_code == 409
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.NEEDS_INFO


async def test_cancel_and_final_states_locked(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    url = f"/api/orders/{order_id}/actions"
    r = await client.post(url, json={"action": "cancel"}, headers=auth)
    assert r.json()["status"] == "cancelled"
    # Cancelled before Dropi had it: the owner can bring it back with a new confirmation.
    again = await client.post(f"/api/orders/{order_id}/actions", json={"action": "confirm"},
                              headers=auth)
    assert again.status_code == 200 and again.json()["status"] == "confirmed"


async def test_cancelled_order_with_dropi_id_stays_closed(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.CANCELLED)
    async with session_factory() as s:
        (await s.get(Order, order_id)).dropi_order_id = "99000001"
        await s.commit()
    r = await client.post(f"/api/orders/{order_id}/actions", json={"action": "confirm"},
                          headers=auth)
    assert r.status_code == 409


async def test_resend_confirmation_enqueues(client, session_factory, queue, auth):
    order_id = await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    r = await client.post(f"/api/orders/{order_id}/actions",
                          json={"action": "resend_confirmation"}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "validated"
    assert queue.jobs[-1][0] == "send_confirmation"


async def test_confirm_office_pickup(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    async with session_factory() as s:
        o = await s.get(Order, order_id)
        o.address1, o.address2 = "Interapidisimo", "Interrapidisimo nemocon"
        await s.commit()
    r = await client.post(f"/api/orders/{order_id}/actions", json={"action": "confirm"},
                          headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "confirmed"
