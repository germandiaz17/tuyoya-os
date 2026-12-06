"""Owner notices: approved templates the panel sends by hand (novedad, dirección, guía...)."""

from sqlalchemy import select

from app.models import Message, Order, OrderStatus
from app.services import notices as notices_service
from tests.test_whatsapp import FakeWhatsApp, make_order


async def test_catalog_lists_owner_notices(client, auth):
    data = (await client.get("/api/orders/notice-templates", headers=auth)).json()
    names = [t["name"] for t in data]
    assert names[0] == "novedad_entrega" and "retomar_conversacion" in names
    assert {t["name"]: t["needs_reason"] for t in data}["novedad_entrega"] is True


async def test_novelty_notice_sends_and_logs(client, session_factory, auth, monkeypatch):
    fake = FakeWhatsApp()
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: fake)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    r = await client.post(f"/api/orders/{order_id}/notices", headers=auth,
                          json={"template": "novedad_entrega", "reason": "no salió nadie"})
    assert r.status_code == 200
    assert r.json()["status"] == "confirmed"  # a notice never changes the order status
    assert "notice_sent" in [e["type"] for e in r.json()["events"]]
    to, name, _, params = fake.sent[-1]
    assert name == "novedad_entrega" and params[2] == "no salió nadie"
    async with session_factory() as s:
        msg = (await s.execute(select(Message).where(Message.order_id == order_id))).scalar_one()
        assert "no salió nadie" in msg.body and msg.template == "novedad_entrega"


async def test_novelty_requires_reason(client, session_factory, auth, monkeypatch):
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: FakeWhatsApp())
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    r = await client.post(f"/api/orders/{order_id}/notices", headers=auth,
                          json={"template": "novedad_entrega"})
    assert r.status_code == 422


async def test_unknown_template_and_missing_tracking(client, session_factory, auth, monkeypatch):
    monkeypatch.setattr(notices_service, "get_whatsapp", lambda: FakeWhatsApp())
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        (await s.get(Order, order_id)).tracking_code = None
        await s.commit()
    url = f"/api/orders/{order_id}/notices"
    bad = await client.post(url, headers=auth, json={"template": "confirmacion_pedido"})
    assert bad.status_code == 400
    no_guide = await client.post(url, headers=auth, json={"template": "pedido_despachado"})
    assert no_guide.status_code == 409
