from decimal import Decimal

from app.services.shopify import normalize_phone, parse_order
from tests.conftest import signed

# Shape of a real Releasit order (#1079 from the Candela campaign), trimmed.
ORDER = {
    "id": 17325635240017,
    "name": "#1079",
    "total_price": "89900.00",
    "currency": "COP",
    "tags": "releasit_cod_form",
    "phone": "+573000000303",
    "shipping_address": {
        "name": "Julieth toro",
        "phone": "+573000000303",
        "address1": "Av calle 17# 126 23",
        "address2": "Apt 1304 torre 1",
        "city": "Bogotá",
        "province": "Cundinamarca",
    },
    "line_items": [{"quantity": 2, "title": "Crema Candela 300 ml"}],
    "note_attributes": [
        {"name": "Nombre completo", "value": "Julieth toro"},
        {"name": "Teléfono", "value": "3000000303"},
    ],
}


def test_parse_order_reads_releasit_payload():
    parsed = parse_order(ORDER)
    assert parsed.shopify_name == "#1079"
    assert parsed.customer_name == "Julieth toro"
    assert parsed.phone == "+573000000303"
    assert parsed.city == "Bogotá"
    assert parsed.quantity == 2
    assert parsed.total == Decimal("89900.00")


def test_normalize_phone():
    assert normalize_phone("300 000 0303") == "+573000000303"
    assert normalize_phone("+57 300-000-0303") == "+573000000303"
    assert normalize_phone("12345") is None
    assert normalize_phone(None) is None


async def test_rejects_bad_signature(client):
    body, headers = signed(ORDER)
    headers["X-Shopify-Hmac-Sha256"] = "bad"
    response = await client.post("/webhooks/shopify", content=body, headers=headers)
    assert response.status_code == 401


async def test_ingests_order_and_enqueues_processing(client, queue, auth):
    body, headers = signed(ORDER)
    response = await client.post("/webhooks/shopify", content=body, headers=headers)
    assert response.status_code == 200
    order_id = int(response.json()["order_id"])

    assert queue.jobs == [
        ("process_new_order", (order_id,), f"process_new_order:{order_id}")
    ]

    detail = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert detail["status"] == "received"
    assert detail["phone"] == "+573000000303"
    assert [e["type"] for e in detail["events"]] == ["ingested"]
    assert detail["products"] == [{"title": "Crema Candela 300 ml", "quantity": 2}]

    listed = (await client.get("/api/orders", headers=auth)).json()
    assert listed[0]["products"] == [{"title": "Crema Candela 300 ml", "quantity": 2}]


async def test_duplicate_delivery_is_processed_once(client, queue, auth):
    body, headers = signed(ORDER, webhook_id="same-id")
    first = await client.post("/webhooks/shopify", content=body, headers=headers)
    second = await client.post("/webhooks/shopify", content=body, headers=headers)
    assert first.json()["status"] == "ok"
    assert second.json()["status"] == "duplicate"
    assert len(queue.jobs) == 1
    assert len((await client.get("/api/orders", headers=auth)).json()) == 1


async def test_test_order_never_enqueued(client, queue, auth):
    payload = {**ORDER, "id": 1, "name": "#T1", "tags": "releasit_cod_form, prueba"}
    body, headers = signed(payload, webhook_id="wh-test")
    response = await client.post("/webhooks/shopify", content=body, headers=headers)
    order_id = int(response.json()["order_id"])
    detail = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert detail["status"] == "test"
    assert detail["is_test"] is True
    assert queue.jobs == []


async def test_update_does_not_enqueue_again(client, queue, auth):
    body, headers = signed(ORDER, webhook_id="c1")
    await client.post("/webhooks/shopify", content=body, headers=headers)
    changed = {**ORDER, "shipping_address": {**ORDER["shipping_address"], "address2": "Torre 2"}}
    body, headers = signed(changed, topic="orders/updated", webhook_id="u1")
    response = await client.post("/webhooks/shopify", content=body, headers=headers)
    order_id = int(response.json()["order_id"])
    detail = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert detail["address2"] == "Torre 2"
    assert len(queue.jobs) == 1
