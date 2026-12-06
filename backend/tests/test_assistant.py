import json
from itertools import count
from types import SimpleNamespace

from sqlalchemy import select

from app import worker
from app.models import Message, Order, OrderEvent, OrderStatus
from app.services.assistant import Assistant, history
from app.services.dropi_mcp import McpToolResult
from tests.test_whatsapp import (
    PHONE,
    FakeRedis,
    FakeWhatsApp,
    _settings_override,  # noqa: F401  (autouse: signs webhooks with the test secret)
    inbound_payload,
    make_order,
    sign,
    wa_settings,
)

_wamids = count(1)


class TextWhatsApp(FakeWhatsApp):
    def __init__(self):
        super().__init__()
        self.texts = []

    async def send_text(self, to, body):
        self.texts.append((to, body))
        return f"wamid.T{next(_wamids)}"


def use(name: str, **args):
    return SimpleNamespace(type="tool_use", id=f"tu_{name}", name=name, input=args)


def say(text: str):
    return SimpleNamespace(type="text", text=text)


class ScriptedMessages:
    """Fake `client.messages`: each create() returns the next scripted round (a list of blocks)."""

    def __init__(self, *rounds):
        self.rounds = list(rounds)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, default=str)))  # snapshot: messages grow
        blocks = self.rounds.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(stop_reason=stop, content=blocks)


class FakeMcp:
    """Fake Dropi MCP session answering with the real output formats."""

    configured = True

    def __init__(self, replies: dict[str, str] | None = None, fail: str | None = None):
        self.replies = {**DROPI_TEXTS, **(replies or {})}
        self.fail = fail
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.fail == name:
            raise RuntimeError("boom")
        return McpToolResult(tool=name, text=self.replies[name], ms=12)

    async def list_tools(self):
        return []


DROPI_TEXTS = {
    "search_cities": 'items[1]{id,department_id,name,cod_dane,zip_code}:\n'
                     '  510,1,VILLAVICENCIO,"50001000",""\ncount: 1',
    "quote_shipping": (
        "carriers[3]{carrier,service,shipping_cost,insurance,trajectory,error}:\n"
        "  VELOCES,normal,null,null,\"\",La transportadora no está disponible para este envío.\n"
        "  ENVIA,normal,19105.5,null,NACIONAL,null\n"
        "  TCC,normal,19825.4,1498.5,NACIONAL,null\n"
        "count: 3\ncurrency: COP"
    ),
    "get_order": (
        'order_id: "88000001"\nstatus: NOVEDAD\ncustomer:\n  name: Ana Pérez\n'
        'tracking_code: "000000000001"'
    ),
}


def scripted(*rounds) -> tuple[Assistant, ScriptedMessages]:
    messages = ScriptedMessages(*rounds)
    return Assistant(wa_settings(), client=SimpleNamespace(messages=messages)), messages


def setup(monkeypatch, session_factory, assistant, mcp=None):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings(anthropic_api_key="k"))
    monkeypatch.setattr(worker, "get_assistant", lambda: assistant)
    monkeypatch.setattr(worker, "get_dropi_mcp", lambda: mcp or NoMcp())
    wa = TextWhatsApp()
    monkeypatch.setattr(worker, "get_whatsapp", lambda: wa)
    return wa


class NoMcp:
    configured = False


async def order_with_reply(session_factory, text: str, **kw) -> tuple[int, int]:
    order_id = await make_order(session_factory, status=kw.pop("status", OrderStatus.NEEDS_INFO),
                                **kw)
    async with session_factory() as s:
        msg = Message(order_id=order_id, phone=PHONE, direction="inbound", body=text,
                      external_id=f"wamid.in.{order_id}", status="received")
        s.add(msg)
        await s.commit()
        return order_id, msg.id


async def incomplete(session_factory, text: str):
    order_id, message_id = await order_with_reply(session_factory, text)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.customer_name = "Ana"
        order.address2 = ""
        await s.commit()
    return order_id, message_id


async def events_of(session_factory, type_: str) -> list[OrderEvent]:
    async with session_factory() as s:
        query = select(OrderEvent).where(OrderEvent.type == type_).order_by(OrderEvent.id)
        return list((await s.execute(query)).scalars())


# ---- webhook -> job ------------------------------------------------------------------------


async def test_free_text_in_needs_info_schedules_answer(client, session_factory, queue):
    order_id = await make_order(session_factory, status=OrderStatus.NEEDS_INFO)
    body = json.dumps(inbound_payload("wamid.X", "Pérez, barrio Laureles")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    name, args, job_id = queue.jobs[-1]
    assert name == "answer_customer" and args[0] == order_id
    assert queue.deferred[job_id] == 12


async def test_button_reply_does_not_schedule_answer(client, session_factory, queue):
    await make_order(session_factory)
    body = json.dumps(inbound_payload("wamid.Y", "Sí, confirmo", kind="button")).encode()
    await client.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert [j[0] for j in queue.jobs] == ["send_ack"]  # only the thank-you, no assistant


# ---- answer_customer ---------------------------------------------------------------------


async def test_completed_data_validates_and_sends_confirmation_now(session_factory, monkeypatch):
    assistant, _ = scripted(
        [use("actualizar_datos_entrega", nombre_completo="Ana Pérez",
             barrio_apto_referencias="Barrio Laureles, apto 301")],
        [say("¡Gracias!")],
    )
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "Pérez, barrio Laureles apto 301")
    redis = FakeRedis()

    assert await worker.answer_customer({"redis": redis}, order_id, message_id) == "validated"
    assert wa.texts == []  # the confirmation template does the talking
    assert redis.jobs[0][:2] == ("send_confirmation", (order_id, True))
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.VALIDATED
        assert (order.customer_name, order.address2) == ("Ana Pérez", "Barrio Laureles, apto 301")
    edited = (await events_of(session_factory, "edited"))[0]
    assert edited.source == "assistant"
    assert edited.data["changes"]["customer_name"] == {"from": "Ana", "to": "Ana Pérez"}
    call = (await events_of(session_factory, "tool_call"))[0]
    assert call.source == "assistant"
    assert call.data["server"] == "tuyos" and call.data["tool"] == "actualizar_datos_entrega"
    assert call.data["ok"] is True and isinstance(call.data["ms"], int)
    # same message again: already answered
    assert await worker.answer_customer({"redis": redis}, order_id, message_id) == "skipped"


async def test_partial_data_keeps_asking(session_factory, monkeypatch):
    assistant, messages = scripted(
        [use("actualizar_datos_entrega", nombre_completo="Ana Pérez")],
        [say("¿Me regalas el barrio?")],
    )
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "Me llamo Ana Pérez")

    assert await worker.answer_customer({}, order_id, message_id) == "needs_info"
    assert wa.texts == [(PHONE, "¿Me regalas el barrio?")]
    assert "barrio" in messages.calls[0]["messages"][0]["content"]
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.NEEDS_INFO
        out = (await s.execute(select(Message).where(Message.direction == "outbound"))).scalar_one()
        assert out.body == "¿Me regalas el barrio?"
    types = [e.type for e in (await events_of(session_factory, "missing_data_requested"))]
    assert types and await events_of(session_factory, "chat_answered")


async def test_reply_falls_back_to_fixed_text(session_factory, monkeypatch):
    assistant, _ = scripted([say("")])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "hola")
    await worker.answer_customer({}, order_id, message_id)
    assert "me falta: apellido y barrio" in wa.texts[0][1]


async def test_only_latest_message_is_answered(session_factory, monkeypatch):
    assistant, messages = scripted()
    setup(monkeypatch, session_factory, assistant)
    order_id, first_id = await incomplete(session_factory, "hola")
    async with session_factory() as s:
        s.add(Message(order_id=order_id, phone=PHONE, direction="inbound", body="Pérez",
                      external_id="wamid.later", status="received"))
        await s.commit()
    assert await worker.answer_customer({}, order_id, first_id) == "superseded"
    assert messages.calls == []


async def test_cancel_request_goes_to_human(session_factory, monkeypatch):
    assistant, _ = scripted(
        [use("solicitar_cancelacion", motivo="ya no lo quiere")], [say("Listo")]
    )
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "ya no lo quiero")
    assert await worker.answer_customer({}, order_id, message_id) == "exception"
    assert "asesor" in wa.texts[0][1]
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status_reason == "cliente pidió cancelar por chat"


async def test_question_while_awaiting_confirmation_is_answered(session_factory, monkeypatch):
    reply = "Llega en 2 a 5 días hábiles. Escríbeme *sí* para confirmar 🙌"
    assistant, messages = scripted([say(reply)])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "¿cuándo llega?", status=OrderStatus.AWAITING_CONFIRMATION
    )
    assert await worker.answer_customer({}, order_id, message_id) == "awaiting_confirmation"
    assert wa.texts == [(PHONE, reply)]
    assert "confirmar_pedido" in messages.calls[0]["messages"][0]["content"]


async def test_address_fix_while_awaiting_resends_confirmation(session_factory, monkeypatch):
    assistant, _ = scripted([use("actualizar_datos_entrega", direccion="Calle 12 # 20-30")],
                            [say("ok")])
    setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "perdón, es calle 12", status=OrderStatus.AWAITING_CONFIRMATION
    )
    redis = FakeRedis()
    assert await worker.answer_customer({"redis": redis}, order_id, message_id) == "validated"
    assert redis.jobs[0][0] == "send_confirmation"


async def test_chat_cannot_move_order_to_blocked_zone_silently(session_factory, monkeypatch):
    assistant, _ = scripted(
        [use("actualizar_datos_entrega", ciudad="Leticia", departamento="Amazonas")], [say("ok")]
    )
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "es en Leticia")
    assert await worker.answer_customer({}, order_id, message_id) == "exception"
    assert "asesor" in wa.texts[0][1]


async def test_short_name_never_replaces_full_name(session_factory, monkeypatch):
    assistant, _ = scripted([use("actualizar_datos_entrega", nombre_completo="Ana")], [say("ok")])
    setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(session_factory, "Ana")
    await worker.answer_customer({}, order_id, message_id)
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).customer_name == "Ana Pérez"


async def test_not_configured(session_factory, monkeypatch):
    class Off:
        configured = False

    setup(monkeypatch, session_factory, Off())
    order_id, message_id = await incomplete(session_factory, "hola")
    assert await worker.answer_customer({}, order_id, message_id) == "not_configured"


async def test_text_confirmation_through_tool_sends_the_button_ack(session_factory, monkeypatch):
    """Real customer: 'Ok si lo nesecito' (typo) when the intent shortcut did not catch it."""
    assistant, _ = scripted([use("confirmar_pedido")], [say("¡Perfecto, gracias!")])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "Ok si lo nesecito", status=OrderStatus.AWAITING_CONFIRMATION
    )
    assert await worker.answer_customer({}, order_id, message_id) == "confirmed"
    assert "quedó confirmado" in wa.texts[0][1] and "Ten listos $89.900" in wa.texts[0][1]
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        assert order.status == OrderStatus.CONFIRMED
        assert order.status_reason == "cliente confirmó por chat"
    assert (await events_of(session_factory, "ack_sent"))[0].data == {"kind": "confirm"}
    call = (await events_of(session_factory, "tool_call"))[0]
    assert (call.data["tool"], call.data["ok"]) == ("confirmar_pedido", True)


async def test_confirm_refused_when_data_is_incomplete(session_factory, monkeypatch):
    assistant, _ = scripted([use("confirmar_pedido")], [say("Me falta tu barrio 🙏")])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await incomplete(session_factory, "si")
    assert await worker.answer_customer({}, order_id, message_id) == "needs_info"
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.NEEDS_INFO
    assert wa.texts == [(PHONE, "Me falta tu barrio 🙏")]
    call = (await events_of(session_factory, "tool_call"))[0]
    assert call.data["ok"] is False


async def test_shipping_order_without_reply_is_silent(session_factory, monkeypatch):
    assistant, _ = scripted([say("")])
    wa = setup(monkeypatch, session_factory, assistant)
    order_id, message_id = await order_with_reply(
        session_factory, "gracias", status=OrderStatus.IN_TRANSIT
    )
    assert await worker.answer_customer({}, order_id, message_id) == "no_reply"
    assert wa.texts == []


# ---- Assistant (Claude client) -----------------------------------------------------------


def sample_order() -> Order:
    return Order(id=1, shopify_name="#1", customer_name="Ana", department="Antioquia",
                 city="Medellín", address1="Calle 10", address2="", total=89900,
                 status=OrderStatus.NEEDS_INFO, events=[], raw={})


async def test_agent_loop_runs_tools_and_feeds_results_back():
    from app.services.assistant import ToolsCtx

    assistant, messages = scripted(
        [use("actualizar_datos_entrega", direccion="Calle 10 # 2-3")], [say(" Hola Ana ")]
    )
    order = sample_order()
    turns = history([Message(direction="outbound", body="¿Tu dirección?"),
                     Message(direction="inbound", body="calle 10 # 2-3")])
    ctx = ToolsCtx(order=order, settings=wa_settings())
    outcome = await assistant.run(order, turns, ["dirección completa"], "pide datos", ctx)
    assert outcome.text == "Hola Ana" and outcome.tool_calls == 1 and outcome.rounds == 2
    first, second = messages.calls
    assert first["model"] == "claude-haiku-5-5" and first["output_config"] == {"effort": "low"}
    assert "[cliente] calle 10 # 2-3" in first["messages"][0]["content"]
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "tu_actualizar_datos_entrega"
    assert order.address1 == "Calle 10 # 2-3"


async def test_agent_stops_after_six_rounds():
    from app.services.assistant import ToolsCtx

    assistant, messages = scripted(*[[use("pasar_a_humano", motivo="x")] for _ in range(8)])
    order = sample_order()
    outcome = await assistant.run(order, [], [], "x", ToolsCtx(order=order, settings=wa_settings()))
    assert outcome.text is None and len(messages.calls) == 6


async def test_refusal_gives_no_reply():
    from app.services.assistant import ToolsCtx

    class Refusing:
        async def create(self, **kw):
            return SimpleNamespace(stop_reason="refusal", content=[])

    assistant = Assistant(wa_settings(), client=SimpleNamespace(messages=Refusing()))
    order = sample_order()
    outcome = await assistant.run(order, [], [], "x", ToolsCtx(order=order, settings=wa_settings()))
    assert outcome.text is None
