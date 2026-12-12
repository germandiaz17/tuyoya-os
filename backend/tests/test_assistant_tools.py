"""The agent's tools: Dropi MCP (quote, status), TuyOS (data, confirm, handoff) and the traces."""

from sqlalchemy import select

from app import worker
from app.models import Order, OrderEvent, OrderStatus
from app.services.conversations import intent
from tests.test_assistant import (
    FakeMcp,
    _settings_override,  # noqa: F401  (autouse: signs webhooks with the test secret)
    events_of,
    order_with_reply,
    say,
    scripted,
    setup,
    use,
)
from tests.test_whatsapp import PHONE, make_order


def tool_calls(events: list[OrderEvent]) -> list[dict]:
    return [e.data for e in events]


async def test_cotizar_envio_quotes_and_leaves_a_trace(session_factory, monkeypatch):
    mcp = FakeMcp()
    assistant, messages = scripted(
        [use("cotizar_envio", ciudad="Villavicencio", departamento="Meta")],
        [say("Sí llegamos a Villavicencio 🙌")],
    )
    wa = setup(monkeypatch, session_factory, assistant, mcp)
    order_id, message_id = await order_with_reply(
        session_factory, "¿llegan a Villavicencio?", status=OrderStatus.AWAITING_CONFIRMATION
    )
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.raw = {"line_items": [{"title": "Crema Candela 300 ml", "price": "44950",
                                     "quantity": 2}]}
        await s.commit()
    await worker.answer_customer({}, order_id, message_id)

    names = [c[0] for c in mcp.calls]
    assert names == ["search_cities", "quote_shipping"]
    quote = mcp.calls[1][1]
    assert quote["destination_city"]["id"] == 510 and quote["cash_on_delivery"] is True
    assert quote["products"] == [{"id": 2106565, "price": 44950.0, "quantity": 2,
                                  "type": "SIMPLE"}]
    # the model got the cheapest *available* carrier (VELOCES errored)
    result = messages.calls[1]["messages"][-1]["content"][0]["content"]
    assert "ENVIA" in result and "$19.106" in result and "VELOCES" not in result
    assert wa.texts == [(PHONE, "Sí llegamos a Villavicencio 🙌")]

    traces = tool_calls(await events_of(session_factory, "tool_call"))
    assert [(t["server"], t["tool"], t["ok"]) for t in traces] == [
        ("dropi", "search_cities", True), ("dropi", "quote_shipping", True)]
    assert "ENVIA" in traces[1]["summary"] and len(traces[1]["summary"]) <= 140
    assert all(isinstance(t["ms"], int) for t in traces)
    assert {e.source for e in await events_of(session_factory, "tool_call")} == {"assistant"}


async def test_estado_envio_only_reads_this_orders_dropi_id(session_factory, monkeypatch):
    mcp = FakeMcp()
    assistant, messages = scripted(
        [use("estado_envio", order_id="11111111")],  # the model tries to pass another id
        [say("Tu pedido tiene una novedad, un asesor te contacta 🙏")],
    )
    wa = setup(monkeypatch, session_factory, assistant, mcp)
    order_id, message_id = await order_with_reply(
        session_factory, "¿dónde va mi pedido?", status=OrderStatus.INCIDENT
    )
    async with session_factory() as s:
        (await s.get(Order, order_id)).dropi_order_id = "88000001"
        await s.commit()
    assert await worker.answer_customer({}, order_id, message_id) == "incident"
    assert mcp.calls == [("get_order", {"id": "88000001"})]
    assert "NOVEDAD" in messages.calls[1]["messages"][-1]["content"][0]["content"]
    assert wa.texts
    trace = tool_calls(await events_of(session_factory, "tool_call"))[0]
    assert trace["tool"] == "get_order" and trace["summary"] == "estado en Dropi: NOVEDAD"


async def test_estado_envio_without_dropi_order_is_an_error_result(session_factory, monkeypatch):
    mcp = FakeMcp()
    assistant, messages = scripted([use("estado_envio")], [say("Lo estamos preparando 🙌")])
    setup(monkeypatch, session_factory, assistant, mcp)
    order_id, message_id = await order_with_reply(
        session_factory, "¿ya salió?", status=OrderStatus.CONFIRMED
    )
    await worker.answer_customer({}, order_id, message_id)
    assert mcp.calls == []
    result = messages.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert tool_calls(await events_of(session_factory, "tool_call"))[0]["ok"] is False


async def test_mcp_failure_is_an_error_result_not_an_exception(session_factory, monkeypatch):
    mcp = FakeMcp(fail="search_cities")
    assistant, messages = scripted(
        [use("buscar_ciudad", nombre="Bello")], [say("Un asesor te confirma 🙏")]
    )
    wa = setup(monkeypatch, session_factory, assistant, mcp)
    order_id, message_id = await order_with_reply(
        session_factory, "¿llegan a Bello?", status=OrderStatus.AWAITING_CONFIRMATION
    )
    await worker.answer_customer({}, order_id, message_id)
    assert messages.calls[1]["messages"][-1]["content"][0]["is_error"] is True
    assert wa.texts
    trace = tool_calls(await events_of(session_factory, "tool_call"))[0]
    assert (trace["ok"], trace["tool"]) == (False, "search_cities")


async def test_dropi_tools_not_offered_when_mcp_not_connected(session_factory, monkeypatch):
    assistant, messages = scripted([say("Hola 🙌")], [say("Hola 🙌")])
    setup(monkeypatch, session_factory, assistant)  # no MCP
    order_id, message_id = await order_with_reply(
        session_factory, "hola", status=OrderStatus.AWAITING_CONFIRMATION
    )
    await worker.answer_customer({}, order_id, message_id)
    offered = {t["name"] for t in messages.calls[0]["tools"]}
    assert offered == {"actualizar_datos_entrega", "confirmar_pedido", "solicitar_cancelacion",
                       "pasar_a_humano"}

    mcp = FakeMcp()
    assistant, messages = scripted([say("Hola 🙌")])
    setup(monkeypatch, session_factory, assistant, mcp)
    order_id, message_id = await order_with_reply(
        session_factory, "hola", status=OrderStatus.AWAITING_CONFIRMATION, shopify_id=2,
        phone="+573009998877",
    )
    await worker.answer_customer({}, order_id, message_id)
    assert {"buscar_ciudad", "cotizar_envio", "estado_envio"} <= {
        t["name"] for t in messages.calls[0]["tools"]}


async def test_unavailable_dropi_tool_is_refused(session_factory, monkeypatch):
    assistant, messages = scripted([use("estado_envio")], [say("Un asesor te cuenta")])
    setup(monkeypatch, session_factory, assistant)  # no MCP
    order_id, message_id = await order_with_reply(
        session_factory, "¿dónde va?", status=OrderStatus.IN_TRANSIT
    )
    await worker.answer_customer({}, order_id, message_id)
    assert messages.calls[1]["messages"][-1]["content"][0]["is_error"] is True


async def test_handoff_in_shipping_state_shows_in_owner_attention(
    session_factory, monkeypatch, client
):
    assistant, _ = scripted(
        [use("pasar_a_humano", motivo="quiere cambiar la dirección")],
        [say("Un asesor te escribe pronto 🙏")],
    )
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "necesito cambiar la dirección", status=OrderStatus.IN_TRANSIT
    )
    assert await worker.answer_customer({}, order_id, message_id) == "in_transit"
    assert wa.texts[0][1].startswith("Un asesor")
    handoff = (await events_of(session_factory, "handoff"))[0]
    assert handoff.data == {"reason": "quiere cambiar la dirección"}
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.IN_TRANSIT  # shipping states stay as they are
        assert "quiere cambiar la dirección" in order.status_reason
        assert order.status_reason.startswith("Cliente respondió: ")
    assert (await events_of(session_factory, "customer_reply"))


async def test_handoff_elsewhere_sets_exception_with_reason(session_factory, monkeypatch):
    assistant, _ = scripted([use("pasar_a_humano", motivo="está molesto")], [say("ok")])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "esto es una estafa", status=OrderStatus.AWAITING_CONFIRMATION
    )
    assert await worker.answer_customer({}, order_id, message_id) == "exception"
    async with session_factory() as s:
        assert "está molesto" in (await s.get(Order, order_id)).status_reason
    assert "asesor" in wa.texts[0][1]


async def test_data_edit_refused_on_shipped_order(session_factory, monkeypatch):
    assistant, _ = scripted([use("actualizar_datos_entrega", direccion="Otra calle 1")],
                            [say("Un asesor lo revisa")])
    setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "mi dirección es otra calle 1", status=OrderStatus.DISPATCHED
    )
    await worker.answer_customer({}, order_id, message_id)
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).address1 == "Calle 10 # 20-30"


async def test_confirm_from_validated_runs_the_risk_rules(session_factory, monkeypatch):
    from sqlalchemy.orm import selectinload

    from app.services.assistant import ToolsCtx, execute_tool
    from app.services.dropi import CarrierQuote
    from tests.test_risk_dispatch import FakeDropi
    from tests.test_whatsapp import wa_settings

    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    for quotes, expected in (([CarrierQuote("ENVIA", 45000, 1)], OrderStatus.EXCEPTION),
                             ([CarrierQuote("ENVIA", 15000, 1)], OrderStatus.CONFIRMED)):
        monkeypatch.setattr("app.services.dropi.get_dropi", lambda q=quotes: FakeDropi(q))
        async with session_factory() as s:
            query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
            order = (await s.execute(query)).scalar_one()
            order.status, order.status_reason = OrderStatus.VALIDATED, ""
            ctx = ToolsCtx(order=order, settings=wa_settings())
            text, is_error = await execute_tool(ctx, "confirmar_pedido", {})
            assert order.status == expected
            assert is_error == (expected == OrderStatus.EXCEPTION)
            assert ctx.confirmed == (expected == OrderStatus.CONFIRMED)


# ---- intent: clear affirmative free text confirms without AI -------------------------------


def test_free_text_yes_confirms():
    for text in ["si", "Sí", "SI!", "ok si", "ok sí lo necesito", "Ok si lo nesecito",
                 "si lo quiero", "confirmo", "dale", "Sí, gracias 👍", "sii"]:
        assert intent(text) == "confirm", text


def test_ambiguous_text_is_not_a_confirmation():
    for text in ["ok", "okay", "hola", "si pero cuándo llega", "sí, ¿cuándo llega?",
                 "no", "si no es molestia", "ok gracias", "no sé si lo quiero"]:
        assert intent(text) is None, text
    assert intent("no confirmo") == "cancel"


async def test_text_yes_confirms_the_waiting_order_from_the_webhook(
    client, session_factory, queue
):
    import json

    from tests.test_whatsapp import inbound_payload, sign

    order_id = await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION)
    body = json.dumps(inbound_payload("wamid.NES", "Ok si lo nesecito")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert [j[0] for j in queue.jobs] == ["send_ack"]
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.CONFIRMED
        assert order.status_reason == "cliente confirmó por WhatsApp"


async def test_texts_in_shipping_and_confirmed_states_get_an_answer(
    client, session_factory, queue
):
    import json

    from tests.test_whatsapp import inbound_payload, sign

    await make_order(session_factory, status=OrderStatus.IN_TRANSIT)
    body = json.dumps(inbound_payload("wamid.S1", "¿dónde va mi pedido?")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert queue.jobs[-1][0] == "answer_customer"
    # a button reply or media never schedules the assistant
    queue.jobs.clear()
    body = json.dumps(inbound_payload("wamid.S2", "x", kind="button")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert queue.jobs == []


# ---- owner's attention list ------------------------------------------------------------------


async def test_summary_lists_orders_waiting_for_confirmation_in_dropi(client, session_factory):
    waiting = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=1)
    plain = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2)
    async with session_factory() as s:
        (await s.get(Order, waiting)).status_reason = "Confirmar en Dropi: pedido 88000002"
        (await s.get(Order, plain)).status_reason = "cliente confirmó por chat"
        await s.commit()
    from app.auth import create_token

    headers = {"Authorization": f"Bearer {create_token('key-test')}"}
    data = (await client.get("/api/orders/summary", headers=headers)).json()
    assert [o["id"] for o in data["attention"]] == [waiting]


def test_yes_with_other_intent_is_not_a_fast_confirmation():
    """QA A4: "si" plus cancel/return/change words, numbers or extras goes to the assistant."""
    for text in ["si cancelo", "sí, cancelen el pedido", "si lo cancelo", "si mejor devuélvanlo",
                 "si cambia la dirección", "si 3001234567", "si no", "si el domingo",
                 "si ya no lo quiero", "si a otra direccion", "si pero cambiar la direccion",
                 "sí quiero cancelar", "si, devuelvan el pedido"]:
        assert intent(text) is None, text


def test_natural_plain_confirmations_still_confirm():
    for text in ["sí", "si señor", "sí claro", "dale", "listo sí", "claro que sí", "👍", "✅",
                 "🆗", "Sí 👍", "si gracias", "si despacha ya", "de una", "por supuesto"]:
        assert intent(text) == "confirm", text
    for text in ["ok", "okay", "listo", "claro", "👎"]:
        assert intent(text) is None, text
