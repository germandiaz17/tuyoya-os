"""Duet, the proactive agent: `pendientes` (cheap, with cursor), `reintentar` and `brief_diario`."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import agent_mcp
from app.config import Settings
from app.models import (
    Message,
    MessageDirection,
    Order,
    OrderEvent,
    OrderStatus,
    Setting,
    StockSnapshot,
    Task,
    TaskStatus,
)
from app.services import notices as notices_service
from tests.test_board import call
from tests.test_board import mcp_db as mcp_db  # noqa: F401  (fixture)
from tests.test_whatsapp import PHONE, FakeWhatsApp

SETTINGS = Settings(dropi_product_map='{"candela": 2106565}', demo_mode=False)


@pytest.fixture(autouse=True)
def _env(monkeypatch, queue):
    monkeypatch.setattr(agent_mcp, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(agent_mcp, "get_queue", lambda: queue)


async def add_order(session_factory, n, status, events=(), hours_old=0.0, **kw) -> int:
    async with session_factory() as s:
        order = Order(
            shopify_id=1000 + n, shopify_name=f"#{n}", status=status,
            status_reason=kw.pop("reason", None), customer_name=f"Cliente {n}",
            phone=kw.pop("phone", PHONE), department="Antioquia", city="Medellín",
            address1="Calle 10 # 20-30", address2="Barrio Laureles, apto 301", quantity=1,
            total=Decimal("89900"), raw={"line_items": [{"quantity": 1, "title": "Candela"}]},
            events=[OrderEvent(type=t, source="system", data=d) for t, d in events], **kw,
        )
        order.updated_at = datetime.now(UTC) - timedelta(hours=hours_old)
        s.add(order)
        await s.commit()
        return order.id


async def add_critical_stock(session_factory) -> None:
    async with session_factory() as s:
        s.add(StockSnapshot(product_key="candela", dropi_product_id=2106565, variation_id=None,
                            label="Crema Candela", stock=5, taken_at=datetime.now(UTC)))
        await s.commit()


# ---- pendientes ---------------------------------------------------------------------------


async def test_pendientes_prioritizes_and_orders(mcp_db, session_factory):  # noqa: F811
    await add_order(session_factory, 1, OrderStatus.INCIDENT, hours_old=5,
                    events=[("notice_sent", {"template": "novedad_entrega"})])
    await add_order(session_factory, 2, OrderStatus.EXCEPTION, hours_old=30,
                    reason="R4: comprador con devoluciones")
    await add_order(session_factory, 3, OrderStatus.AT_OFFICE, carrier="Coordinadora")
    await add_order(session_factory, 4, OrderStatus.AWAITING_CONFIRMATION, hours_old=30)
    await add_order(session_factory, 5, OrderStatus.AWAITING_CONFIRMATION, hours_old=2)  # fresh
    await add_critical_stock(session_factory)
    async with session_factory() as s:
        s.add(Task(title="Creativo del Kit", status=TaskStatus.REVIEW))
        await s.commit()

    data = await call("pendientes")
    items = data["nuevos"]
    assert [i["prioridad"] for i in items] == ["alta", "alta", "alta", "media", "media", "media"]
    # alta: oldest first (exception 30 h, incident 5 h, stock just read)
    assert [i["tipo"] for i in items[:3]] == ["excepcion", "novedad", "stock"]
    assert items[0]["clave"].endswith(":exception") and items[0]["pedido"] == "#2"
    assert "R4" in items[0]["resumen"] and items[0]["herramienta"] == "cambiar_estado_pedido"
    assert items[1]["clave"].startswith("pedido:") and ":incident:" in items[1]["clave"]
    assert items[2]["clave"] == "stock:candela:critical" and items[2]["herramienta"] == "ver_stock"
    assert {i["tipo"] for i in items[3:]} == {"en_oficina", "sin_respuesta", "tarea"}
    tarea = next(i for i in items if i["tipo"] == "tarea")
    assert tarea["clave"].startswith("tarea:") and tarea["clave"].endswith(":review")
    assert tarea["herramienta"] == "" and tarea["pedido"] is None
    assert data["abiertos"] == 6 and data["por_tipo"]["sin_respuesta"] == 1  # #5 is not stale
    assert "revisado_en" in data


async def test_pendientes_dropi_failure_and_failed_message(mcp_db, session_factory):  # noqa: F811
    await add_order(session_factory, 1, OrderStatus.EXCEPTION, reason="Dropi rechazó",
                    events=[("dropi_create_failed", {"detail": "sin saldo"})])
    oid = await add_order(session_factory, 2, OrderStatus.DISPATCHED)
    async with session_factory() as s:
        s.add(Message(order_id=oid, phone=PHONE, direction=MessageDirection.OUTBOUND,
                      template="pedido_despachado", body="x", status="failed"))
        await s.commit()
    items = (await call("pendientes"))["nuevos"]
    by_type = {i["tipo"]: i for i in items}
    assert by_type["dropi_fallido"]["prioridad"] == "alta"
    assert by_type["dropi_fallido"]["herramienta"] == "reintentar"
    assert by_type["mensaje_fallido"]["prioridad"] == "media"
    assert by_type["mensaje_fallido"]["clave"].endswith(":failed")
    assert by_type["mensaje_fallido"]["herramienta"] == "reintentar"


async def test_solo_nuevos_hides_reported_and_resurfaces(mcp_db, session_factory):  # noqa: F811
    oid = await add_order(session_factory, 1, OrderStatus.EXCEPTION, reason="R3")
    first = await call("pendientes", agente="Duet")
    assert len(first["nuevos"]) == 1
    again = await call("pendientes", agente="Duet")
    assert again["nuevos"] == [] and again["abiertos"] == 1
    other = await call("pendientes", agente="Otro agente")  # each agent has its own cursor
    assert len(other["nuevos"]) == 1

    async def set_status(status):
        async with session_factory() as s:
            (await s.get(Order, oid)).status = status
            await s.commit()

    await set_status(OrderStatus.CANCELLED)  # resolved: the key drops out
    gone = await call("pendientes", agente="Duet")
    assert gone["nuevos"] == [] and gone["abiertos"] == 0
    await set_status(OrderStatus.EXCEPTION)  # comes back: new again
    back = await call("pendientes", agente="Duet")
    assert [i["clave"] for i in back["nuevos"]] == [first["nuevos"][0]["clave"]]


async def test_solo_nuevos_false_does_not_move_the_cursor(mcp_db, session_factory):  # noqa: F811
    await add_order(session_factory, 1, OrderStatus.EXCEPTION, reason="R3")
    full = await call("pendientes", solo_nuevos=False)
    assert len(full["items"]) == 1 and "nuevos" not in full
    async with session_factory() as s:
        assert await s.get(Setting, "agent_seen:Duet") is None
    assert len((await call("pendientes"))["nuevos"]) == 1  # still new
    async with session_factory() as s:
        before = (await s.get(Setting, "agent_seen:Duet")).value
    assert len((await call("pendientes", solo_nuevos=False))["items"]) == 1
    async with session_factory() as s:
        assert (await s.get(Setting, "agent_seen:Duet")).value == before


# ---- reintentar ---------------------------------------------------------------------------


async def events_of(session_factory, oid):
    async with session_factory() as s:
        rows = await s.execute(select(OrderEvent).where(OrderEvent.order_id == oid)
                               .order_by(OrderEvent.id))
        return list(rows.scalars())


async def test_reintentar_rejects_unknown_que_and_unknown_order(mcp_db, session_factory):  # noqa: F811
    await add_order(session_factory, 1, OrderStatus.EXCEPTION)
    bad = await call("reintentar", agente="Duet", pedido="#1", que="todo")
    assert bad["ok"] is False and "dropi" in bad["mensaje"]
    missing = await call("reintentar", agente="Duet", pedido="#99", que="dropi")
    assert missing["ok"] is False
    with pytest.raises(Exception, match="agente"):
        await call("reintentar", agente="", pedido="#1", que="dropi")


@pytest.mark.parametrize("que", ["dropi", "confirmacion", "mensaje"])
async def test_reintentar_refuses_shipped_and_closed(mcp_db, session_factory, queue, que):  # noqa: F811
    shipped = await add_order(session_factory, 1, OrderStatus.DISPATCHED)
    closed = await add_order(session_factory, 2, OrderStatus.DELIVERED)
    for ref in ("#1", "#2"):
        if que == "mensaje" and ref == "#1":
            continue  # a shipped order may still get a failed notice again (nothing failed here)
        out = await call("reintentar", agente="Duet", pedido=ref, que=que)
        assert out["ok"] is False
    assert queue.jobs == []
    for oid, status in ((shipped, "dispatched"), (closed, "delivered")):
        assert not any(e.type == "agent_action" for e in await events_of(session_factory, oid))
        async with session_factory() as s:
            assert (await s.get(Order, oid)).status.value == status


async def test_reintentar_dropi_matches_the_panel(mcp_db, session_factory, client, auth):  # noqa: F811
    failed = [("dropi_create_failed", {"detail": "Dropi caído"})]
    agent_id = await add_order(session_factory, 1, OrderStatus.EXCEPTION, events=failed)
    panel_id = await add_order(session_factory, 2, OrderStatus.EXCEPTION, events=failed)
    out = await call("reintentar", agente="Duet", pedido="#1", que="dropi")
    assert out["ok"] is True
    resp = await client.post(f"/api/orders/{panel_id}/retry-dropi", headers=auth)
    assert resp.status_code == 200 and resp.json()["status"] == "confirmed"
    async with session_factory() as s:
        assert (await s.get(Order, agent_id)).status == OrderStatus.CONFIRMED
    events = await events_of(session_factory, agent_id)
    signed = events[-1]
    assert signed.type == "agent_action" and signed.source == "agente"
    assert signed.data["agente"] == "Duet" and signed.data["action"] == "retry_dropi"
    assert events[-2].type == "status_changed" and events[-2].data["to"] == "confirmed"
    # same rules as the panel: a second retry (no longer an exception) is refused
    again = await call("reintentar", agente="Duet", pedido="#1", que="dropi")
    assert again["ok"] is False
    # and without a Dropi failure there is nothing to retry
    await add_order(session_factory, 3, OrderStatus.EXCEPTION)
    assert (await call("reintentar", agente="Duet", pedido="#3", que="dropi"))["ok"] is False


async def test_reintentar_confirmacion_matches_the_panel(  # noqa: F811
    mcp_db, session_factory, queue, client, auth
):
    agent_id = await add_order(session_factory, 1, OrderStatus.AWAITING_CONFIRMATION)
    panel_id = await add_order(session_factory, 2, OrderStatus.AWAITING_CONFIRMATION)
    out = await call("reintentar", agente="Duet", pedido="#1", que="confirmacion")
    assert out["ok"] is True
    resp = await client.post(f"/api/orders/{panel_id}/actions", headers=auth,
                             json={"action": "resend_confirmation"})
    assert resp.status_code == 200 and resp.json()["status"] == "validated"
    async with session_factory() as s:
        assert (await s.get(Order, agent_id)).status == OrderStatus.VALIDATED
    jobs = [j for j in queue.jobs if j[0] == "send_confirmation"]
    assert [j[1] for j in jobs] == [(agent_id,), (panel_id,)]
    signed = (await events_of(session_factory, agent_id))[-1]
    assert (signed.type, signed.source) == ("agent_action", "agente")
    assert signed.data["agente"] == "Duet" and signed.data["action"] == "resend_confirmation"


async def test_reintentar_confirmacion_needs_complete_data(mcp_db, session_factory, queue):  # noqa: F811
    oid = await add_order(session_factory, 1, OrderStatus.AWAITING_CONFIRMATION, phone=None)
    out = await call("reintentar", agente="Duet", pedido="#1", que="confirmacion")
    assert out["ok"] is False and "incompletos" in out["mensaje"]
    assert queue.jobs == []
    async with session_factory() as s:
        assert (await s.get(Order, oid)).status == OrderStatus.NEEDS_INFO  # review kept, like API


async def test_reintentar_mensaje_sends_the_failed_notice_again(  # noqa: F811
    mcp_db, session_factory, monkeypatch
):
    fake = FakeWhatsApp()
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: fake)
    oid = await add_order(session_factory, 1, OrderStatus.DISPATCHED, events=[
        ("notice_sent", {"template": "novedad_entrega", "reason": "no había nadie"})])
    async with session_factory() as s:
        s.add(Message(order_id=oid, phone=PHONE, direction=MessageDirection.OUTBOUND,
                      template="novedad_entrega", body="x", status="failed", external_id="w1"))
        await s.commit()
    items = (await call("pendientes"))["nuevos"]
    assert [i["tipo"] for i in items] == ["mensaje_fallido"]

    out = await call("reintentar", agente="Duet", pedido="#1", que="mensaje")
    assert out["ok"] is True, out
    assert fake.sent[-1][1] == "novedad_entrega"  # same template, same reason
    async with session_factory() as s:
        sent = (await s.execute(select(Message).order_by(Message.id))).scalars().all()
    assert [m.status for m in sent] == ["retried", "sent"]
    events = await events_of(session_factory, oid)
    assert events[-1].type == "agent_action" and events[-1].data["agente"] == "Duet"
    assert events[-1].data["action"] == "retry_message"
    assert (await call("pendientes"))["abiertos"] == 0  # resolved
    nothing = await call("reintentar", agente="Duet", pedido="#1", que="mensaje")
    assert nothing["ok"] is False and len(fake.sent) == 1


# ---- brief_diario -------------------------------------------------------------------------


async def test_brief_diario_compact_numbers(mcp_db, session_factory):  # noqa: F811
    moved = [("status_changed", {"to": "confirmed"}), ("status_changed", {"to": "delivered"})]
    await add_order(session_factory, 1, OrderStatus.DELIVERED, events=moved)
    await add_order(session_factory, 2, OrderStatus.INCIDENT)
    await add_order(session_factory, 3, OrderStatus.EXCEPTION, reason="R3")
    await add_critical_stock(session_factory)

    data = await call("brief_diario")
    assert set(data) == {"hoy", "ayer", "novedades_abiertas", "pendientes_alta", "ultimos_7_dias",
                         "stock", "revisado_en"}
    for day in (data["hoy"], data["ayer"]):
        assert set(day) == {"fecha", "pedidos_creados", "confirmados", "despachados",
                            "entregados", "devueltos"}
    assert data["hoy"]["fecha"] != data["ayer"]["fecha"]
    # the three orders were created and their events written just now (Bogotá today)
    assert data["hoy"]["pedidos_creados"] + data["ayer"]["pedidos_creados"] == 3
    assert data["hoy"]["confirmados"] + data["ayer"]["confirmados"] == 1
    assert data["hoy"]["entregados"] + data["ayer"]["entregados"] == 1
    assert data["hoy"]["devueltos"] == 0 and data["hoy"]["despachados"] == 0
    assert data["novedades_abiertas"] == 1
    assert data["pendientes_alta"] == 3  # exception + incident + critical stock
    week = data["ultimos_7_dias"]
    assert {"ganancia_real", "ventas_efectivas", "gasto_meta", "roas_real", "roas_meta",
            "productos", "desde", "hasta"} <= set(week)
    assert all(set(p) == {"producto", "veredicto", "ganancia_real"} for p in week["productos"])
    assert data["stock"] == [{"producto": "Crema Candela", "nivel": "critical",
                              "dias_restantes": data["stock"][0]["dias_restantes"], "unidades": 5}]
    assert "pedidos" not in data  # no order lists
