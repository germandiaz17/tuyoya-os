import json

import pytest

from app import agent_mcp
from app.models import OrderStatus
from tests.test_whatsapp import make_order


@pytest.fixture
def mcp_db(session_factory, monkeypatch):
    monkeypatch.setattr(agent_mcp, "SessionLocal", session_factory)
    sent = []

    async def fake_push(session, settings, payload):
        sent.append(payload)
        return 1

    monkeypatch.setattr(agent_mcp, "send_push", fake_push)
    return sent


async def call(name, **args):
    result = await agent_mcp.mcp.call_tool(name, args)
    assert not result.is_error, result.content
    if result.structured_content is not None:
        data = result.structured_content
        return data.get("result", data)
    return json.loads(result.content[0].text)


async def test_agent_task_flow_and_gate(mcp_db):
    task = await call("crear_tarea", agente="Cazador de productos", titulo="Shortlist semana 48",
                      puerta=1, producto="Olla Freidora", departamento="Producto")
    assert task["product"] == "Olla Freidora" and task["status"] == "todo"
    await call("actualizar_tarea", agente="Cazador de productos", id=task["id"], estado="doing")
    with pytest.raises(Exception, match="Puerta 1"):  # gated: only the owner closes it
        await call("actualizar_tarea", agente="Cazador de productos", id=task["id"], estado="done")
    done = await call("pedir_aprobacion", agente="Cazador de productos", id=task["id"],
                      entregable="03 Productos/Shortlist.md", resumen="5 productos, recomiendo 2")
    assert done["status"] == "review" and done["assignee"] == "german"
    assert mcp_db and "Puerta 1" in mcp_db[0]["title"]
    summary = await call("resumen")
    assert summary["tareas_por_estado"] == {"review": 1}


async def test_agent_name_required(mcp_db):
    with pytest.raises(Exception, match="nombre de agente"):
        await call("crear_tarea", agente="german", titulo="x")


async def test_agent_reads_orders(mcp_db, session_factory):
    await make_order(session_factory, status=OrderStatus.CONFIRMED)
    orders = await call("listar_pedidos", estado="confirmed")
    assert orders[0]["pedido"] == "#1" and "telefono" not in orders[0]
    detail = await call("ver_pedido", pedido="#1")
    assert detail["telefono"] and detail["direccion"] == "Calle 10 # 20-30"


async def test_owner_board_api(client, auth):
    r = await client.post("/api/board/tasks", headers=auth,
                          json={"title": "Aprobar creativos olla", "gate": 2, "product": "Olla"})
    task = r.json()
    r = await client.patch(f"/api/board/tasks/{task['id']}", headers=auth,
                           json={"status": "done", "comment": "aprobado"})
    assert r.status_code == 200 and r.json()["status"] == "done"
    listing = (await client.get("/api/board/tasks?status=done", headers=auth)).json()
    assert listing["counts"] == {"done": 1} and len(listing["items"]) == 1
    assert (await client.get("/api/board/tasks")).status_code == 401


async def test_agent_endpoint_hidden_without_token(client, monkeypatch):
    r = await client.post("/agent/anything/mcp", json={})
    assert r.status_code == 404
