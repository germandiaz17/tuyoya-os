"""QA regressions: corrections surviving Shopify updates, webhook failure paths, input bounds."""

import copy
import types
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import Settings
from app.main import app
from app.models import Order, OrderStatus, WebhookReceipt
from app.queue import get_queue
from app.services import requeue
from app.services.assistant import ToolsCtx, _actualizar_datos
from app.services.shopify import normalize_phone, verify_hmac
from app.services.whatsapp import verify_signature
from tests.conftest import FakeQueue, signed
from tests.test_whatsapp import make_order

ORDER = {
    "id": 17325635240017, "name": "#1079", "total_price": "89900.00", "currency": "COP",
    "tags": "", "phone": "+573000000303",
    "shipping_address": {
        "name": "Julieth Toro Ruiz", "phone": "+573000000303", "address1": "Calle 10 # 20-30",
        "address2": "Barrio Centro", "city": "Bogotá", "province": "Cundinamarca",
    },
    "line_items": [{"quantity": 1, "title": "Crema Candela 300 ml", "price": "89900", "sku": ""}],
}


async def post(client, payload, topic="orders/create", webhook_id="wh-1"):
    body, headers = signed(payload, topic=topic, webhook_id=webhook_id)
    return await client.post("/webhooks/shopify", content=body, headers=headers)


async def only_order(session_factory) -> Order:
    async with session_factory() as s:
        return (await s.execute(select(Order))).scalar_one()


async def set_status(session_factory, status: OrderStatus) -> None:
    async with session_factory() as s:
        order = (await s.execute(select(Order))).scalar_one()
        order.status = status
        await s.commit()


# ---- A1: corrections survive orders/updated ----------------------------------------------


async def test_panel_patch_survives_shopify_update(client, session_factory, auth):
    await post(client, ORDER)
    await set_status(session_factory, OrderStatus.VALIDATED)
    order = await only_order(session_factory)
    response = await client.patch(
        f"/api/orders/{order.id}",
        json={"address1": "Carrera 7 # 45-10", "phone": "310 555 1212", "city": "Soacha",
              "department": "Cundinamarca"},
        headers=auth,
    )
    assert response.status_code == 200
    await post(client, ORDER, topic="orders/updated", webhook_id="wh-2")  # tags, payments...
    order = await only_order(session_factory)
    assert order.address1 == "Carrera 7 # 45-10"
    assert order.phone == "+573105551212"
    assert order.city == "Soacha"


async def test_assistant_correction_survives_shopify_update(client, session_factory):
    await post(client, ORDER)
    await set_status(session_factory, OrderStatus.AWAITING_CONFIRMATION)
    async with session_factory() as s:
        order = (await s.execute(select(Order))).scalar_one()
        await s.refresh(order, ["events"])
        ctx = ToolsCtx(order=order, settings=Settings())
        await _actualizar_datos(ctx, {"direccion": "Carrera 7 # 45-10", "ciudad": "Soacha"})
        await s.commit()
    await post(client, ORDER, topic="orders/updated", webhook_id="wh-2")
    order = await only_order(session_factory)
    assert (order.address1, order.city) == ("Carrera 7 # 45-10", "Soacha")


async def test_shopify_update_revalidates_validated_order(client, session_factory, queue):
    await post(client, ORDER)
    await set_status(session_factory, OrderStatus.VALIDATED)
    broken = copy.deepcopy(ORDER)
    broken["shipping_address"]["address1"] = "x"
    await post(client, broken, topic="orders/updated", webhook_id="wh-2")
    assert (await only_order(session_factory)).status == OrderStatus.NEEDS_INFO


async def test_shopify_update_without_data_change_keeps_status(client, session_factory):
    await post(client, ORDER)
    await set_status(session_factory, OrderStatus.AWAITING_CONFIRMATION)
    await post(client, ORDER, topic="orders/updated", webhook_id="wh-2")
    assert (await only_order(session_factory)).status == OrderStatus.AWAITING_CONFIRMATION


@pytest.mark.parametrize("status", [
    OrderStatus.AWAITING_GUIDE, OrderStatus.DISPATCHED, OrderStatus.IN_TRANSIT,
    OrderStatus.DELIVERED, OrderStatus.RETURNED, OrderStatus.CANCELLED,
])
async def test_patch_refuses_shipped_or_closed_orders(client, session_factory, auth, status):
    order_id = await make_order(session_factory, status=status)
    response = await client.patch(
        f"/api/orders/{order_id}", json={"address1": "Otra calle 5 # 1-1"}, headers=auth
    )
    assert response.status_code == 409


async def test_patch_rejects_null_phone(client, session_factory, auth):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    for phone in (None, "", "12345"):
        response = await client.patch(
            f"/api/orders/{order_id}", json={"phone": phone}, headers=auth
        )
        assert response.status_code == 422
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).phone is not None


# ---- A3: enqueue failure and the requeue sweep -------------------------------------------


class BoomQueue:
    async def enqueue(self, *args, **kwargs):
        raise ConnectionError("redis down")


async def test_enqueue_failure_drops_receipt_so_retry_is_processed(client, session_factory):
    app.dependency_overrides[get_queue] = lambda: BoomQueue()
    body, headers = signed(ORDER, webhook_id="wh-boom")
    with pytest.raises(ConnectionError):
        await client.post("/webhooks/shopify", content=body, headers=headers)
    async with session_factory() as s:
        assert (await s.execute(select(WebhookReceipt))).first() is None

    retry_queue = FakeQueue()
    app.dependency_overrides[get_queue] = lambda: retry_queue
    response = await client.post("/webhooks/shopify", content=body, headers=headers)
    assert response.status_code == 200 and response.json()["status"] == "ok"
    order = await only_order(session_factory)
    assert [j[0] for j in retry_queue.jobs] == ["process_new_order"]
    assert retry_queue.jobs[0][1] == (order.id,)


async def test_requeue_sweep_picks_up_stuck_received_orders(client, session_factory, monkeypatch):
    await post(client, ORDER)
    monkeypatch.setattr(requeue, "SessionLocal", session_factory)
    sweep_queue = FakeQueue()
    assert await requeue.requeue_received({}, sweep_queue) == 0  # too recent
    async with session_factory() as s:
        order = (await s.execute(select(Order))).scalar_one()
        order.created_at = datetime.now(UTC) - timedelta(minutes=6)
        await s.commit()
    assert await requeue.requeue_received({}, sweep_queue) == 1
    assert sweep_queue.jobs[0][0] == "process_new_order"
    await set_status(session_factory, OrderStatus.VALIDATED)
    assert await requeue.requeue_received({}, sweep_queue) == 0


# ---- M5: cancelled in Shopify ------------------------------------------------------------


async def test_shopify_cancel_cancels_unshipped_order_and_enqueues_nothing(client, session_factory):
    await post(client, ORDER)
    cancelled = {**ORDER, "cancelled_at": "2026-12-10T10:00:00-05:00"}
    update_queue = FakeQueue()
    app.dependency_overrides[get_queue] = lambda: update_queue
    await post(client, cancelled, topic="orders/updated", webhook_id="wh-2")
    assert (await only_order(session_factory)).status == OrderStatus.CANCELLED
    assert update_queue.jobs == []


async def test_shopify_cancel_on_new_order_is_not_enqueued(client, session_factory, queue):
    await post(client, {**ORDER, "cancelled_at": "2026-12-10T10:00:00-05:00"})
    assert (await only_order(session_factory)).status == OrderStatus.CANCELLED
    assert queue.jobs == []


async def test_shopify_cancel_does_not_touch_shipped_order(client, session_factory):
    await post(client, ORDER)
    await set_status(session_factory, OrderStatus.IN_TRANSIT)
    await post(client, {**ORDER, "cancelled_at": "2026-12-10T10:00:00-05:00"},
               topic="orders/updated", webhook_id="wh-2")
    assert (await only_order(session_factory)).status == OrderStatus.IN_TRANSIT


# ---- M1: Dropi webhook ids ---------------------------------------------------------------


async def test_dropi_webhook_job_id_is_a_time_bucket(client, queue, monkeypatch):
    from app.api import webhooks_dropi
    from app.config import get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(dropi_webhook_secret="s3cret")
    times = iter([1000.0, 1005.0, 1030.0])
    monkeypatch.setattr(
        webhooks_dropi, "time", types.SimpleNamespace(time=lambda: next(times))
    )
    for _ in range(3):
        assert (await client.post("/webhooks/dropi?token=s3cret")).status_code == 202
    ids = [j[2] for j in queue.jobs]
    assert ids[0] == ids[1] != ids[2]  # a burst collapses, a later call runs


# ---- M4: phones --------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [
    "3001234567", "573001234567", "+57 300 123 4567", "0057 300 123 4567", "+57-300-123-4567",
])
def test_normalize_phone_accepts_colombian_mobiles(raw):
    assert normalize_phone(raw) == "+573001234567"


@pytest.mark.parametrize("raw", [
    "30012345678", "03001234567", "0573001234567", "3001234567 ext 2", "6011234567",
    "+12025550123", "57300123456", "5730012345678", "abc", "",
])
def test_normalize_phone_rejects_everything_else(raw):
    assert normalize_phone(raw) is None


async def test_order_with_bad_phone_is_ingested_without_phone(client, session_factory):
    payload = copy.deepcopy(ORDER)
    payload["phone"] = payload["shipping_address"]["phone"] = "30012345678"
    await post(client, payload)
    assert (await only_order(session_factory)).phone is None


# ---- B1: non-ASCII credentials -----------------------------------------------------------


def test_signature_checks_do_not_raise_on_non_ascii():
    assert verify_hmac(b"{}", "é", "secret") is False
    assert verify_signature(b"{}", "sha256=é", "secret") is False


async def test_non_ascii_credentials_give_401(client):
    assert (await client.get("/api/orders", headers={"Authorization": "Bearer é.é".encode()})
            ).status_code == 401
    body, headers = signed(ORDER)
    headers["X-Shopify-Hmac-Sha256"] = "é".encode()
    assert (await client.post("/webhooks/shopify", content=body, headers=headers)
            ).status_code == 401
    from app.config import get_settings
    app.dependency_overrides[get_settings] = lambda: Settings(dropi_webhook_secret="s3cret")
    assert (await client.post("/webhooks/dropi?token=é")).status_code == 401


# ---- B2: bounds --------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "/api/orders?limit=-1", "/api/orders?limit=0", "/api/orders?limit=201",
    "/api/orders/99999999999", "/api/orders/0", "/api/board/tasks/99999999999",
])
async def test_out_of_range_numbers_give_422(client, auth, path):
    assert (await client.get(path, headers=auth)).status_code == 422


async def test_out_of_range_id_on_write_routes_gives_422(client, auth):
    big = 99999999999
    assert (await client.patch(f"/api/orders/{big}", json={}, headers=auth)).status_code == 422
    assert (await client.post(f"/api/orders/{big}/retry-dropi", headers=auth)).status_code == 422
    assert (await client.post(f"/api/orders/{big}/actions", json={"action": "cancel"},
                              headers=auth)).status_code == 422
    assert (await client.patch(f"/api/board/tasks/{big}", json={}, headers=auth)
            ).status_code == 422


# ---- B4: malformed signed bodies ---------------------------------------------------------


@pytest.mark.parametrize("payload", [
    [], {}, {"id": "abc"}, {"id": 2**70}, {"id": -5}, {"id": 5, "line_items": "x"},
    {"id": 5, "shipping_address": "x"}, {"id": 5, "total_price": "abc"},
])
async def test_malformed_signed_payload_is_ignored(client, session_factory, queue, payload):
    response = await post(client, payload)
    assert response.status_code in (200, 422)
    async with session_factory() as s:
        assert (await s.execute(select(Order))).first() is None
        assert (await s.execute(select(WebhookReceipt))).first() is None
    assert queue.jobs == []


async def test_signed_non_json_body_is_ignored(client):
    import base64
    import hashlib
    import hmac
    body = b"not json"
    digest = base64.b64encode(hmac.new(b"test-secret", body, hashlib.sha256).digest()).decode()
    response = await client.post("/webhooks/shopify", content=body, headers={
        "X-Shopify-Hmac-Sha256": digest, "X-Shopify-Topic": "orders/create",
        "X-Shopify-Webhook-Id": "wh-x"})
    assert response.status_code in (200, 422)


# ---- B3: create/updated race -------------------------------------------------------------


async def test_concurrent_create_is_absorbed(client, session_factory, monkeypatch):
    """The select misses (another request inserted first): the upsert re-reads, never 500s."""
    await post(client, ORDER)
    from sqlalchemy.ext.asyncio import AsyncSession

    real_execute = AsyncSession.execute
    state = {"hid": False}

    async def blind_once(self, statement, *args, **kwargs):
        result = await real_execute(self, statement, *args, **kwargs)
        sql = str(statement)
        if not state["hid"] and "FROM orders" in sql and "WHERE orders.shopify_id" in sql:
            state["hid"] = True
            return await real_execute(self, select(Order).where(Order.id == -1))
        return result

    monkeypatch.setattr(AsyncSession, "execute", blind_once)
    response = await post(client, ORDER, topic="orders/updated", webhook_id="wh-2")
    assert response.status_code == 200
    async with session_factory() as s:
        assert len((await s.execute(select(Order))).scalars().all()) == 1
