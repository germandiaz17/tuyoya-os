"""Agents act on orders only on the owner's order: notices and confirm/cancel before shipping."""

import pytest

from app.models import Order, OrderStatus
from app.services import notices as notices_service
from tests.test_board import call
from tests.test_board import mcp_db as mcp_db  # noqa: F401  (fixture)
from tests.test_whatsapp import FakeWhatsApp, make_order


async def test_agent_sends_notice_once(mcp_db, session_factory, monkeypatch):  # noqa: F811
    fake = FakeWhatsApp()
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: fake)
    await make_order(session_factory, status=OrderStatus.CONFIRMED)
    data = await call("enviar_aviso", agente="Agente de excepciones", pedido="#1",
                      plantilla="retomar_conversacion")
    assert data["aviso"] == "retomar_conversacion" and data["estado"] == "confirmed"
    assert fake.sent[-1][1] == "retomar_conversacion"
    with pytest.raises(Exception, match="30 minutos"):  # no double send
        await call("enviar_aviso", agente="Agente de excepciones", pedido="#1",
                   plantilla="retomar_conversacion")
    assert len(fake.sent) == 1


async def test_agent_cannot_send_a_non_owner_template(mcp_db, session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: FakeWhatsApp())
    await make_order(session_factory, status=OrderStatus.CONFIRMED)
    with pytest.raises(Exception, match="no permitida"):
        await call("enviar_aviso", agente="Agente de excepciones", pedido="#1",
                   plantilla="confirmacion_pedido")


async def test_agent_cancels_before_shipping_only(mcp_db, session_factory):  # noqa: F811
    await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    data = await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                      accion="cancelar", motivo="cancelado en Dropi")
    assert data["estado"] == "cancelled" and "cancelado en Dropi" in data["motivo"]
    with pytest.raises(Exception, match="ya no admite"):
        await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                   accion="cancelar")


async def test_agent_reopens_a_cancelled_order_that_never_reached_dropi(
    mcp_db, session_factory  # noqa: F811
):
    await make_order(session_factory, status=OrderStatus.CANCELLED)
    data = await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                      accion="confirmar", motivo="la clienta pidió recoger en oficina")
    assert data["estado"] == "confirmed"


async def test_agent_cannot_reopen_a_cancelled_order_with_dropi_id(
    mcp_db, session_factory  # noqa: F811
):
    order_id = await make_order(session_factory, status=OrderStatus.CANCELLED)
    async with session_factory() as s:
        (await s.get(Order, order_id)).dropi_order_id = "99000001"
        await s.commit()
    with pytest.raises(Exception, match="ya no admite"):
        await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                   accion="confirmar")


async def test_agent_cannot_touch_shipped_orders(mcp_db, session_factory):  # noqa: F811
    await make_order(session_factory, status=OrderStatus.IN_TRANSIT)
    with pytest.raises(Exception, match="ya no admite"):
        await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                   accion="cancelar")


async def test_agent_action_needs_a_valid_name_and_action(mcp_db, session_factory):  # noqa: F811
    await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    with pytest.raises(Exception, match="agente"):
        await call("cambiar_estado_pedido", agente="", pedido="#1", accion="cancelar")
    with pytest.raises(Exception, match="confirmar"):
        await call("cambiar_estado_pedido", agente="Agente de excepciones", pedido="#1",
                   accion="borrar")


async def test_agent_edits_units_and_edit_survives_shopify_update(mcp_db, session_factory):  # noqa: F811
    from decimal import Decimal

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models import Order
    from app.services.orders import upsert_from_shopify
    from app.services.shopify import ParsedOrder

    await make_order(session_factory, status=OrderStatus.DISPATCHED)
    data = await call("editar_pedido", agente="Agente de excepciones", pedido="#1",
                      unidades=2, total=99900, barrio="Lara Bonilla", motivo="cliente pidió 2")
    assert data["total"] == 99900.0 and data["barrio"] == "Lara Bonilla"
    assert data["productos"][0].startswith("2 x")
    with pytest.raises(Exception, match="nada que cambiar"):
        await call("editar_pedido", agente="Agente de excepciones", pedido="#1")

    async with session_factory() as session:
        order = (await session.execute(
            select(Order).options(selectinload(Order.events)))).scalar_one()
        payload = {k: v for k, v in order.raw.items() if k != "tuyos_edit"}
        payload["line_items"] = [dict(payload["line_items"][0], quantity=1)]
        parsed = ParsedOrder(shopify_id=1, shopify_name="#1", customer_name="Ana Pérez",
                             phone=order.phone, department="Antioquia", city="Medellín",
                             address1="Calle 10 # 20-30", address2="Apto", quantity=1,
                             total=Decimal("74900"), currency="COP", tags=set())
        await upsert_from_shopify(session, parsed, payload, set())
        assert order.quantity == 2 and int(order.total) == 99900
        assert order.raw["line_items"][0]["quantity"] == 2 and order.address2 == "Lara Bonilla"
        assert any(e.type == "order_edited" for e in order.events)
