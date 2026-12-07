from app.models import Order, OrderStatus
from app.services.orders import add_event
from tests.test_whatsapp import make_order


async def test_detail_returns_trace_and_failure_events_with_data(client, session_factory, auth):
    from sqlalchemy.orm import selectinload

    order_id = await make_order(session_factory, status=OrderStatus.EXCEPTION)
    async with session_factory() as s:
        order = await s.get(Order, order_id, options=[selectinload(Order.events)])
        add_event(order, "tool_call", "dispatch", {
            "server": "dropi", "tool": "create_order", "args": {"city": "Medellín"},
            "summary": "error: rechazado", "ok": False, "ms": 120, "error": "ciudad inválida"})
        add_event(order, "dropi_create_retry", "system",
                  {"attempt": 1, "max": 3, "retry_after": "2026-01-01T10:00:00+00:00"})
        add_event(order, "dropi_create_failed", "system",
                  {"kind": "rejected", "detail": "ciudad inválida", "attempts": 2})
        await s.commit()
    events = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()["events"]
    by_type = {e["type"]: e["data"] for e in events}
    assert by_type["tool_call"]["tool"] == "create_order" and by_type["tool_call"]["ok"] is False
    assert by_type["tool_call"]["error"] == "ciudad inválida"
    assert by_type["dropi_create_retry"]["attempt"] == 1
    assert by_type["dropi_create_failed"]["detail"] == "ciudad inválida"


async def test_risk_assessment_traces_quote_and_fingerprint(session_factory):
    from app.services.dropi import CarrierQuote, Fingerprint
    from app.services.risk import assess
    from tests.test_risk_dispatch import FakeDropi, load, settings

    order = await load(session_factory, await make_order(session_factory))
    await assess(order, FakeDropi([CarrierQuote("COORDINADORA", 21730, 5)],
                                  Fingerprint(88, 12, "Segura")), settings())
    calls = [e.data["tool"] for e in order.events if e.type == "tool_call"]
    assert calls == ["quote_shipping", "get_customer_fingerprint_profile"]
