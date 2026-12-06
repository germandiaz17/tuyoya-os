import pytest

from tests.demo_support import demo_env  # noqa: F401
from tests.test_whatsapp import make_order

ROUTES = [
    ("get", "/api/demo/info"),
    ("get", "/api/demo/state"),
    ("post", "/api/demo/orders"),
    ("post", "/api/demo/inbound"),
    ("post", "/api/demo/orders/1/dropi"),
    ("post", "/api/demo/run"),
    ("post", "/api/demo/reset"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_outside_demo_every_route_is_the_usual_404(client, auth, method, path):
    for headers in ({}, auth):
        response = await getattr(client, method)(path, headers=headers)
        assert response.status_code == 404
        assert response.json() == {"detail": "Not Found"}


async def test_integrations_outside_demo_have_no_simulated_flag(client, auth):
    entries = (await client.get("/api/integrations", headers=auth)).json()
    assert all("simulated" not in e for e in entries)
    assert not any(e["mode"] == "demo" for e in entries)


async def test_demo_needs_the_panel_login_except_info(demo_env, client, auth):  # noqa: F811
    info = await client.get("/api/demo/info")
    assert info.status_code == 200
    assert info.json() == {
        "demo": True, "password_hint": None, "dropi_mode": "demo", "whatsapp": "simulado",
        "shopify": "simulado", "claude": False,
    }
    for method, path in ROUTES[1:]:
        assert (await getattr(client, method)(path)).status_code == 401, path
    assert (await client.get("/api/demo/state", headers=auth)).status_code == 200


async def test_info_shows_the_password_hint_with_the_default_password(
    demo_env, client, monkeypatch  # noqa: F811
):
    from app.config import get_settings

    monkeypatch.delenv("ADMIN_PASSWORD")
    get_settings.cache_clear()
    assert (await client.get("/api/demo/info")).json()["password_hint"] == "demo"


async def test_validation_errors(demo_env, client, auth, session_factory):  # noqa: F811
    async def post(path, body):
        return await client.post(f"/api/demo{path}", json=body, headers=auth)

    # inbound without a destination
    r = await post("/inbound", {"text": "hola"})
    assert r.status_code == 422 and r.json()["detail"] == "indica el pedido o el teléfono"
    assert (await post("/inbound", {"text": ""})).status_code == 422
    assert (await post("/inbound", {"text": "x" * 501, "phone": "3000000201"})).status_code == 422
    assert (await post("/inbound", {"text": "hola", "order_id": 999})).status_code == 404
    assert (await post("/inbound", {"text": "hola", "phone": "3011111111"})).status_code == 409
    assert (await post("/orders", {"scenario": "otro"})).status_code == 422
    assert (await post("/run", {"job": "otro"})).status_code == 422

    # dropi: an order that is not in Dropi yet, an invented status, a missing next state
    step = (await post("/orders", {})).json()
    order_id = step["order"]["id"]
    r = await post(f"/orders/{order_id}/dropi", {})
    assert r.status_code == 409
    assert r.json()["detail"] == "Este pedido aún no está en Dropi: usa «Enviar a Dropi»"
    await post("/inbound", {"order_id": order_id, "text": "Sí, confirmo"})
    await post("/run", {"job": "dispatch"})
    r = await post(f"/orders/{order_id}/dropi", {"status": "ESTADO INVENTADO"})
    assert r.status_code == 422
    r = await post(f"/orders/{order_id}/dropi", {})  # PENDIENTE -> GUIA GENERADA
    assert r.status_code == 200 and r.json()["order"]["status"] == "dispatched"
    await post(f"/orders/{order_id}/dropi", {"status": "devolucion"})
    r = await post(f"/orders/{order_id}/dropi", {"status": "DEVOLUCION"})
    assert r.status_code == 200
    r = await post(f"/orders/{order_id}/dropi", {})
    assert r.status_code == 409 and "siguiente estado" in r.json()["detail"]
    assert (await post("/orders/9999/dropi", {})).status_code == 404

    # a real order is never touched
    real_id = await make_order(session_factory)
    r = await post(f"/orders/{real_id}/dropi", {})
    assert r.status_code == 409 and r.json()["detail"] == "Pedido real: la demo no lo toca"
    r = await post("/inbound", {"text": "hola", "order_id": real_id})
    assert r.status_code == 409


async def test_reset_refuses_with_real_orders_and_reseeds_otherwise(
    demo_env, client, auth, session_factory  # noqa: F811
):
    await client.post("/api/demo/orders", json={}, headers=auth)
    reset = await client.post("/api/demo/reset", headers=auth)
    assert reset.status_code == 200 and reset.json() == {"ok": True, "orders": 10}
    state = (await client.get("/api/demo/state", headers=auth)).json()
    assert len(state["orders"]) == 10
    assert [o["shopify_name"] for o in state["orders"]][:2] == ["#9009", "#9010"]
    assert len(state["dropi"]) == 6 and state["statuses"][0] == "PENDIENTE CONFIRMACION"
    assert {p["profile"] for p in state["phones"]} == {"segura", "riesgosa", "sin_huella"}
    assert all(p["phone"].startswith("+573000000") for p in state["phones"])
    assert state["last_sync"]["checked"] >= 1 and len(state["calls"]) <= 30
    assert state["calls"][0]["seq"] > state["calls"][-1]["seq"]  # newest first
    await make_order(session_factory)
    assert (await client.post("/api/demo/reset", headers=auth)).status_code == 409


async def test_integrations_in_demo_are_simulated(demo_env, client, auth):  # noqa: F811
    entries = {e["key"]: e for e in (await client.get("/api/integrations", headers=auth)).json()}
    assert set(entries) == {"dropi", "whatsapp", "shopify", "claude"}
    dropi = entries["dropi"]
    assert (dropi["connected"], dropi["mode"], dropi["simulated"]) == (True, "demo", True)
    assert dropi["detail"] == "Dropi simulado (modo demo): mismas herramientas del MCP oficial"
    assert len(dropi["tools"]) == 11 and "create_order" in dropi["tools"]
    assert entries["whatsapp"]["simulated"] and entries["whatsapp"]["connected"]
    assert entries["whatsapp"]["detail"] == (
        "Simulado: los mensajes quedan en Chats, no salen a Meta")
    assert entries["shopify"]["detail"] == "Pedidos de ejemplo desde el panel Demo"
    assert entries["claude"]["simulated"] is False and entries["claude"]["connected"] is False
    test = (await client.post("/api/integrations/dropi/test", headers=auth)).json()
    assert test["ok"] is True and test["error"] is None and len(test["tools"]) == 11
    shop = (await client.get("/api/system/shopify", headers=auth)).json()
    assert shop["connected"] is True


async def test_hybrid_integrations_when_a_real_mcp_is_connected(
    demo_env, client, auth, monkeypatch  # noqa: F811
):
    from app.services import dropi_mcp
    from tests.test_demo_dropi import FakeReal

    monkeypatch.setattr(dropi_mcp, "_session", FakeReal())
    from app.services import dropi

    dropi.reset_clients()
    assert (await client.get("/api/demo/info")).json()["dropi_mode"] == "hybrid"
    entries = {e["key"]: e for e in (await client.get("/api/integrations", headers=auth)).json()}
    assert entries["dropi"]["simulated"] is False
    assert entries["dropi"]["detail"].endswith(" · pedidos de demo simulados")
    assert entries["whatsapp"]["simulated"] is True
