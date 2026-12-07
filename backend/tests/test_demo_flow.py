"""The whole demo, through the API: DEMO_MODE=true and no secrets of any kind."""

from sqlalchemy import select

from app.models import Message, Order
from tests.demo_support import demo_env  # noqa: F401


async def post(client, auth, path, json=None):
    response = await client.post(f"/api/demo{path}", json=json or {}, headers=auth)
    assert response.status_code in (200, 201), response.text
    return response.json()


async def order_of(client, auth, order_id):
    response = await client.get(f"/api/orders/{order_id}", headers=auth)
    assert response.status_code == 200
    return response.json()


def event_types(order):
    return [e["type"] for e in order["events"]]


async def test_full_flow_through_the_api(demo_env, client, auth, session_factory):  # noqa: F811
    # 1. a store order arrives -> validated, risk checked, confirmation sent
    step = await post(client, auth, "/orders", {"scenario": "normal", "product": "candela"})
    order = step["order"]
    assert order["status"] == "awaiting_confirmation"
    assert order["shopify_name"].startswith("#91")
    assert any(m["direction"] == "outbound" and m["status"] == "delivered"
               for m in step["messages"])
    assert "process_new_order" in step["jobs"] and "send_confirmation" in step["jobs"]
    order_id = order["id"]

    # 2. the customer confirms
    step = await post(client, auth, "/inbound", {"order_id": order_id, "text": "Sí, confirmo"})
    assert step["order"]["status"] == "confirmed"
    assert any(e["type"] == "ack_sent" for e in step["events"])

    # 3. TuyOS looks in Dropi, then creates the order through the MCP
    step = await post(client, auth, "/run", {"job": "dispatch"})
    detail = await order_of(client, auth, order_id)
    assert detail["status"] == "awaiting_guide"
    assert detail["dropi_order_id"].startswith("9") and len(detail["dropi_order_id"]) == 9
    calls = [e["data"]["tool"] for e in detail["events"] if e["type"] == "tool_call"]
    assert calls == ["quote_shipping", "get_customer_fingerprint_profile", "list_orders",
                     "create_order"]
    assert all(e["data"]["server"] == "dropi" for e in detail["events"] if e["type"] == "tool_call")
    tools = [c["tool"] for c in step["calls"]]
    assert "list_orders" in tools and "create_order" in tools
    assert all(c["simulated"] for c in step["calls"])
    assert any(e["type"] == "tool_call" for e in step["events"])

    # 4. Dropi generates the guide -> dispatched + notice
    step = await post(client, auth, f"/orders/{order_id}/dropi", {"status": "GUIA GENERADA"})
    assert step["order"]["status"] == "dispatched"
    assert step["order"]["tracking_code"].startswith("9")
    assert any(e["type"] == "notice_sent" and e["data"]["template"] == "pedido_despachado"
               for e in step["events"])

    # 5. in transit
    step = await post(client, auth, f"/orders/{order_id}/dropi", {"status": "EN TRANSITO"})
    assert step["order"]["status"] == "in_transit"

    # 6. novelty -> incident + notice
    step = await post(client, auth, f"/orders/{order_id}/dropi",
                      {"status": "NOVEDAD", "novelty": "Dirección no encontrada"})
    assert step["order"]["status"] == "incident"
    assert any(e["type"] == "notice_sent" and e["data"]["template"] in
               ("novedad_entrega", "direccion_no_encontrada") for e in step["events"])

    # 7. the customer answers the novelty
    step = await post(client, auth, "/inbound", {
        "order_id": order_id, "text": "Sí, mañana estoy en casa toda la tarde"})
    assert step["order"]["novelty_action"]["action"] == "reofrecer"

    # 8. delivered
    step = await post(client, auth, f"/orders/{order_id}/dropi", {"status": "ENTREGADO"})
    assert step["order"]["status"] == "delivered"

    state = (await client.get("/api/demo/state", headers=auth)).json()
    assert state["dropi"][0]["status"] == "ENTREGADO"
    assert state["dropi_mode"] == "demo"
    assert state["calls"]


async def test_risky_scenario_goes_to_exception_r3(demo_env, client, auth):  # noqa: F811
    step = await post(client, auth, "/orders", {"scenario": "riesgoso", "product": "olla"})
    assert step["order"]["status"] == "awaiting_confirmation"  # written to anyway
    assert "despacho en espera: R3: comprador con 82% de devoluciones" in step["order"][
        "status_reason"]
    order_id = step["order"]["id"]
    await post(client, auth, "/inbound", {"order_id": order_id, "text": "Sí, confirmo"})
    await post(client, auth, "/run", {"job": "dispatch"})
    detail = await order_of(client, auth, order_id)
    assert detail["status"] == "exception"
    assert detail["status_reason"].startswith("R3: comprador con 82% de devoluciones")


async def test_missing_data_scenario_asks_for_the_neighborhood(demo_env, client, auth):  # noqa: F811
    step = await post(client, auth, "/orders", {"scenario": "faltan_datos"})
    assert step["order"]["status"] == "needs_info"
    assert any(m["template"] for m in step["messages"])


async def test_shopify_already_uploaded_links_instead_of_creating(demo_env, client, auth):  # noqa: F811
    step = await post(client, auth, "/orders", {"scenario": "shopify_sube"})
    order_id = step["order"]["id"]
    await post(client, auth, "/inbound", {"order_id": order_id, "text": "Sí, confirmo"})
    await post(client, auth, "/run", {"job": "dispatch"})
    detail = await order_of(client, auth, order_id)
    assert detail["status"] == "confirmed"
    assert detail["status_reason"].startswith("Confirmar en Dropi: pedido 9")
    assert "dropi_linked" in event_types(detail)
    assert [e["data"]["tool"] for e in detail["events"] if e["type"] == "tool_call"] == [
        "quote_shipping", "get_customer_fingerprint_profile", "list_orders"]


async def test_nothing_reaches_meta_or_the_real_dropi(demo_env, client, auth, session_factory):  # noqa: F811
    await post(client, auth, "/orders", {})
    async with session_factory() as s:
        wamids = (await s.execute(select(Message.external_id))).scalars().all()
        assert wamids and all(w.startswith("wamid.DEMO.") for w in wamids)
        assert (await s.execute(select(Order.shopify_id))).scalars().all()[0] >= 990_000_000_000_000
