from app import agent_mcp
from app.models import Order, OrderStatus
from app.services.shipments import apply_shipment, fulfillment_tracking
from tests.test_board import call
from tests.test_board import mcp_db as mcp_db  # noqa: F401  (fixture)
from tests.test_whatsapp import make_order


def test_fulfillment_tracking():
    payload = {"fulfillments": [{"tracking_number": "240066423512",
                                 "tracking_company": "INTERRAPIDISIMO"}]}
    assert fulfillment_tracking(payload) == ("240066423512", "INTERRAPIDISIMO")
    assert fulfillment_tracking({}) == (None, None)


def _order(status=OrderStatus.CONFIRMED):
    return Order(shopify_id=1, shopify_name="#1", status=status, customer_name="Ana Pérez",
                 phone="+573001112233", events=[])


def test_flow_dispatched_reparto_incident_delivered():
    o = _order()
    assert apply_shipment(o, "GUIA_GENERADA", "074102669350", "ENVIA") == [
        ("pedido_despachado", "")]
    assert o.status == OrderStatus.DISPATCHED and o.carrier == "ENVIA"
    o.events.append(type(o.events[-1])(type="notice_sent", source="system",
                                       data={"template": "pedido_despachado"}))
    assert apply_shipment(o, "GUIA_GENERADA") == []  # same status, already told
    assert apply_shipment(o, "EN REPARTO") == [("sale_a_reparto", "")]
    notices = apply_shipment(o, "NOVEDAD", novelty="DIRECCION DESTINATARIO NO EXISTE")
    assert notices == [("direccion_no_encontrada", "")] and o.status == OrderStatus.INCIDENT
    assert apply_shipment(o, "ENTREGADO") == [] and o.status == OrderStatus.DELIVERED


def test_intento_de_entrega_and_closed_orders():
    o = _order()
    assert apply_shipment(o, "INTENTO DE ENTREGA")[0][0] == "novedad_entrega"
    cancelled = _order(OrderStatus.CANCELLED)
    # cancelled here but moving in Dropi: a human must void it there (no notices)
    assert apply_shipment(cancelled, "EN REPARTO") == []
    assert cancelled.status == OrderStatus.EXCEPTION
    assert cancelled.status_reason == (
        "Cancelado en TuyOS pero Dropi lo tiene en EN REPARTO: anúlalo en Dropi")


async def test_agent_updates_shipment(mcp_db, session_factory, monkeypatch):  # noqa: F811
    queued = []

    class Q:
        async def enqueue(self, *args, **kw):
            queued.append(args)

    monkeypatch.setattr(agent_mcp, "get_queue", lambda: Q())
    await make_order(session_factory, status=OrderStatus.CONFIRMED)
    data = await call("actualizar_envio", agente="Agente de seguimiento", pedido="#1",
                      estado_dropi="EN REPARTO", guia="074102669350", transportadora="ENVIA",
                      dropi_id="97792795")
    assert data["estado"] == "in_transit" and data["dropi"] == "97792795"
    assert data["avisos_en_cola"] == ["pedido_despachado", "sale_a_reparto"]
    assert queued[0][0] == "send_auto_notice"
    again = await call("actualizar_envio", agente="Agente de seguimiento", pedido="97792795",
                       estado_dropi="ENTREGADO")
    assert again["estado"] == "delivered"


def test_incident_not_repeated_after_manual_notice():
    from datetime import UTC, datetime

    from app.models import OrderEvent

    o = _order()
    o.events.append(OrderEvent(type="notice_sent", source="owner", created_at=datetime.now(UTC),
                               data={"template": "direccion_no_encontrada"}))
    assert apply_shipment(o, "NOVEDAD", novelty="DIRECCION DESTINATARIO NO EXISTE") == []


async def test_auto_notice_skips_incident_told_by_hand(session_factory, monkeypatch):  # noqa: F811
    from app import worker
    from app.models import OrderEvent

    async with session_factory() as s:
        o = _order(OrderStatus.INCIDENT)
        o.events.append(OrderEvent(type="notice_sent", source="owner",
                                   data={"template": "novedad_entrega"}))
        s.add(o)
        await s.commit()
        order_id = o.id
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    assert await worker.send_auto_notice({}, order_id, "novedad_entrega", "x") == "already_sent"


def test_any_incident_notice_blocks_the_other_and_generic_reason():
    from app.models import OrderEvent
    o = _order(OrderStatus.IN_TRANSIT)
    o.events.append(OrderEvent(type="notice_sent", source="owner",
                               data={"template": "direccion_no_encontrada"}))
    assert apply_shipment(o, "NOVEDAD") == []  # already told about this incident
    fresh = _order(OrderStatus.IN_TRANSIT)
    assert apply_shipment(fresh, "NOVEDAD") == [
        ("novedad_entrega", "la transportadora reportó una novedad")]


async def test_customer_reply_on_incident_is_flagged_and_pushed(session_factory, monkeypatch):  # noqa: F811
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.services import push
    from app.services.conversations import REPLY_PREFIX, handle_inbound
    from app.services.whatsapp import InboundMessage
    from tests.test_whatsapp import PHONE

    order_id = await make_order(session_factory, OrderStatus.INCIDENT)
    async with session_factory() as s:
        for i, text in enumerate(["Es calle 66b#73a-03", "Boyaca real"]):
            msg = InboundMessage(wamid=f"w{i}", phone=PHONE, text=text, kind="text")
            await handle_inbound(s, msg)
        await s.commit()
    async with session_factory() as s:
        o = (await s.execute(select(Order).where(Order.id == order_id)
                             .options(selectinload(Order.events)))).scalar_one()
        assert o.status_reason == REPLY_PREFIX + "Es calle 66b#73a-03 / Boyaca real"
        assert push.needs_notification(o) and push.reply_is_news(o)


def test_office_notice_first_then_every_two_days_up_to_three():
    from datetime import UTC, datetime, timedelta

    o = _order(OrderStatus.IN_TRANSIT)
    assert apply_shipment(o, "RECLAME EN OFICINA") == [("pedido_en_oficina", "")]
    assert o.status == OrderStatus.AT_OFFICE
    event = type(o.events[-1])

    def told(days_ago):
        o.events.append(event(type="notice_sent", source="system",
                              data={"template": "pedido_en_oficina"},
                              created_at=datetime.now(UTC) - timedelta(days=days_ago)))

    told(0)
    assert apply_shipment(o, "RECLAME EN OFICINA") == []  # just told
    o.events[-1].created_at = datetime.now(UTC) - timedelta(days=2, hours=1)
    assert apply_shipment(o, "RECLAME EN OFICINA") == [("pedido_en_oficina", "")]
    told(4)
    told(2)  # three notices in total -> no more
    o.events[-3].created_at = datetime.now(UTC) - timedelta(days=6)
    o.events[-1].created_at = datetime.now(UTC) - timedelta(days=3)
    assert apply_shipment(o, "RECLAME EN OFICINA") == []
    assert apply_shipment(o, "ENTREGADO") == [] and o.status == OrderStatus.DELIVERED
