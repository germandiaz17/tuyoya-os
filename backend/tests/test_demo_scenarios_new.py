"""The "Funciones nuevas" demo scenarios: each one's backend effect, through the API, with the
real worker / risk / sweep / health code against the simulator. DEMO_MODE=true, no secrets."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Message, MessageDirection, Order, OrderStatus, Setting, Task
from app.services import demo_seed
from app.services.alerts import list_alerts
from app.services.demo import reset_demo
from app.services.demo_dropi import DemoStore
from app.services.health import check_integrations
from tests.demo_support import demo_env  # noqa: F401


async def scenario(client, auth, key):
    response = await client.post("/api/demo/scenarios", json={"key": key}, headers=auth)
    assert response.status_code == 200, response.text
    return response.json()


async def detail(client, auth, order_id):
    return (await client.get(f"/api/orders/{order_id}", headers=auth)).json()


def types(order):
    return [e["type"] for e in order["events"]]


def tool_calls(order, tool):
    return [e["data"] for e in order["events"] if e["type"] == "tool_call"
            and e["data"]["tool"] == tool]


async def test_unknown_scenario_and_login_are_enforced(demo_env, client, auth):  # noqa: F811
    assert (await client.post("/api/demo/scenarios", json={"key": "otro"}, headers=auth)
            ).status_code == 422
    assert (await client.post("/api/demo/scenarios", json={"key": "ciudad"})).status_code == 401


async def test_outside_demo_the_route_is_the_usual_404(client, auth):
    response = await client.post("/api/demo/scenarios", json={"key": "ciudad"}, headers=auth)
    assert response.status_code == 404 and response.json() == {"detail": "Not Found"}


# 1. Dropi refuses the order ---------------------------------------------------------------


async def test_dropi_rejects_then_the_retry_button_creates_it(
    demo_env, client, auth, session_factory  # noqa: F811
):
    step = await scenario(client, auth, "dropi_rechaza")
    assert step["ok"] and "core rejected the request" in step["message"]
    order = step["order"]
    assert order["status"] == "exception"
    assert order["status_reason"].startswith("Dropi rechazó el pedido: ")
    assert "core rejected the request" in order["status_reason"]
    full = await detail(client, auth, order["id"])
    # attempts 1 and 2 were retried automatically; the third gave up
    retries = [e["data"] for e in full["events"] if e["type"] == "dropi_create_retry"]
    assert [r["attempt"] for r in retries] == [1, 2] and all(r["max"] == 3 for r in retries)
    failed = next(e["data"] for e in full["events"] if e["type"] == "dropi_create_failed")
    assert failed["kind"] == "rejected" and "core rejected" in failed["detail"]
    creates = tool_calls(full, "create_order")
    assert len(creates) == 3 and not any(c["ok"] for c in creates)
    assert all("core rejected" in c["error"] for c in creates)
    assert not full["dropi_order_id"]
    # the simulator saw two payloads per try (the client's second attempt) and all failed
    assert [c["ok"] for c in step["calls"] if c["tool"] == "create_order"] == [False] * 6

    # the owner's button, then the worker's dispatch: now Dropi accepts
    retry = await client.post(f"/api/orders/{order['id']}/retry-dropi", headers=auth)
    assert retry.status_code == 200 and retry.json()["status"] == "confirmed"
    run = await client.post("/api/demo/run", json={"job": "dispatch"}, headers=auth)
    assert run.status_code == 200
    after = await detail(client, auth, order["id"])
    assert after["status"] == "awaiting_guide" and after["dropi_order_id"].startswith("9")
    assert "dropi_created" in types(after)


async def test_the_rejection_budget_is_per_phone_and_spent(demo_env):  # noqa: F811
    from app.services.demo_dropi import DemoMcpSession, MemoryStore

    store = MemoryStore()
    session = DemoMcpSession(store)
    await store.set_reject("3000000801", 1)
    args = {"name": "Ana", "surname": "Gil", "dir": "Calle 1 # 2-3", "city": "BOGOTA",
            "phone": "3000000801", "products": [{"id": 2106565, "quantity": 1, "price": 74900}]}
    first = await session.call_tool("create_order", args)
    assert first.is_error and "core rejected the request" in first.text
    assert not (await session.call_tool("create_order", args)).is_error
    other = await session.call_tool("create_order", {**args, "phone": "3000000301"})
    assert not other.is_error


# 2. A city Dropi does not know ------------------------------------------------------------


async def test_city_cleaned_found_and_unknown_city_asks_the_customer(
    demo_env, client, auth  # noqa: F811
):
    step = await scenario(client, auth, "ciudad")
    assert step["ok"] and "CALI" in step["message"]
    bad = step["order"]
    assert bad["status"] == "needs_info" and bad["city"] == "Valle del Sol"
    bad_full = await detail(client, auth, bad["id"])
    assert "city_unrecognized" in types(bad_full)
    assert not any(e["type"] == "status_changed" and e["data"]["to"] == "awaiting_confirmation"
                   for e in bad_full["events"])  # no confirmation was sent
    assert any("ciudad" in m["body"].lower() for m in step["messages"]
               if m["direction"] == "outbound")
    state = (await client.get("/api/demo/state", headers=auth)).json()
    cali = next(o for o in state["orders"] if o["city"] == "Cali Valle")
    cali_full = await detail(client, auth, cali["id"])
    assert cali_full["status"] == "awaiting_guide", cali_full["status_reason"]
    risk = next(e["data"] for e in cali_full["events"] if e["type"] == "risk_assessed")
    assert risk["dropi_city"] == "CALI"
    dropi_row = next(d for d in state["dropi"] if d["shop_order_number"] == cali["shopify_name"])
    assert dropi_row["city"] == "CALI"


async def test_search_cities_matches_like_dropi(demo_env):  # noqa: F811
    from app.services.demo_dropi import DemoMcpSession, MemoryStore

    session = DemoMcpSession(MemoryStore())

    async def names(text):
        result = await session.call_tool("search_cities", {"name": text})
        return [r["name"] for r in result.data.get("items", [])] if result.data else []

    assert await names("Cali") == ["CALI", "CALIMA"]  # partial, exact name first
    assert await names("cali") == ["CALI", "CALIMA"]  # no case or accents
    assert await names("Fusagasugá") == ["FUSAGASUGA"]
    assert await names("Cali Valle") == []  # the whole text must be inside the name
    assert await names("Valle del Sol") == []


# 3. Size and color ------------------------------------------------------------------------


async def test_variable_product_shows_the_variant_and_sends_variation_id(
    demo_env, client, auth  # noqa: F811
):
    step = await scenario(client, auth, "talla_color")
    assert step["ok"] and "variation_id 5001202" in step["message"]
    confirmation = next(m for m in step["messages"] if m["direction"] == "outbound"
                        and m["template"])
    assert "1 x Polo Piqué Premium (M / Verde Militar)" in confirmation["body"]
    full = await detail(client, auth, step["order"]["id"])
    assert full["status"] == "awaiting_guide"
    create = tool_calls(full, "create_order")[0]
    assert create["ok"] and create["args"]["products"][0]["variation_id"] == 5001202
    sim = next(c for c in step["calls"] if c["tool"] == "create_order")
    assert sim["args"]["products"][0]["variation_id"] == 5001202


async def test_simulator_refuses_a_variable_product_without_variation(demo_env):  # noqa: F811
    from app.services.demo_dropi import DemoMcpSession, MemoryStore

    session = DemoMcpSession(MemoryStore())
    args = {"name": "Ana", "surname": "Gil", "dir": "Calle 1 # 2-3", "city": "BOGOTA",
            "phone": "3000000301", "products": [{"id": 2293984, "quantity": 1, "price": 79900}]}
    refused = await session.call_tool("create_order", args)
    assert refused.is_error and "talla y color" in refused.text
    args["products"][0]["variation_id"] = 5001202
    assert not (await session.call_tool("create_order", args)).is_error


# 4. A natural yes -------------------------------------------------------------------------


async def test_natural_words_confirm_without_the_assistant(demo_env, client, auth):  # noqa: F811
    step = await scenario(client, auth, "palabras_naturales")
    assert step["ok"] and step["order"]["status"] == "confirmed"
    full = await detail(client, auth, step["order"]["id"])
    assert any(e["type"] == "status_changed" and e["data"]["to"] == "confirmed"
               and e["source"] == "whatsapp" for e in full["events"])
    assert "ack_sent" in types(full)
    assert "assistant_failed" not in types(full) and "chat_answered" not in types(full)
    assert any(m["direction"] == "inbound" and m["body"] == "Así es mi pedido tal cual"
               for m in step["messages"])


# 5. A novelty nobody answers --------------------------------------------------------------


async def test_unanswered_novelty_resends_at_24h_and_alerts_at_48h(
    demo_env, client, auth, session_factory  # noqa: F811
):
    step = await scenario(client, auth, "novedad_sin_respuesta")
    assert step["ok"]
    async with session_factory() as s:
        rows = (await s.execute(
            select(Order).where(Order.status == OrderStatus.INCIDENT)
            .options(selectinload(Order.events)).order_by(Order.id)
        )).scalars().all()
    day, two_days = rows[-2], rows[-1]
    day_types = [e.type for e in day.events]
    assert "followup_resent" in day_types and "followup_alert" not in day_types
    assert "followup_resent" in [e.type for e in two_days.events]
    alert = next(e for e in two_days.events if e.type == "followup_alert")
    assert alert.data["stage"] == 48 and alert.data["to"] == 0  # push is absent in the demo
    notices = [e for e in day.events if e.type == "notice_sent"]
    assert len(notices) >= 2 and any(e.data.get("followup") for e in notices)
    assert step["order"]["id"] == two_days.id
    # running it again changes nothing (idempotent follow-ups)
    from app.config import get_settings
    from app.services.sweep import run_followups

    async with session_factory() as s:
        again = await run_followups(s, get_settings())
    assert again == {"resent": 0, "alerts": 0}


# 6. A message nobody answered -------------------------------------------------------------


async def test_unanswered_message_can_be_reanswered(
    demo_env, client, auth, queue  # noqa: F811
):
    step = await scenario(client, auth, "mensaje_sin_respuesta")
    order = step["order"]
    phone = order["phone"]
    assert queue.jobs == [] or all(j[0] != "answer_customer" for j in queue.jobs)
    thread = (await client.get(f"/api/conversations/{phone.lstrip('+')}", headers=auth)).json()
    assert thread["messages"][-1]["direction"] == "inbound"  # the button shows in Chats
    assert thread["messages"][-1]["body"].startswith("Una pregunta")
    res = await client.post(f"/api/conversations/{phone.lstrip('+')}/reanswer", headers=auth)
    assert res.status_code == 200 and res.json()["order_id"] == order["id"]
    assert queue.jobs[-1][0] == "answer_customer"


# 7. A broken integration ------------------------------------------------------------------


async def test_assistant_credit_failure_turns_health_red_and_back(
    demo_env, client, auth, session_factory  # noqa: F811
):
    await scenario(client, auth, "palabras_naturales")  # any demo order to hang the event on
    step = await scenario(client, auth, "integracion_caida")
    assert step["ok"]
    health = (await client.get("/api/integrations/health", headers=auth)).json()
    anthropic = next(i for i in health if i["key"] == "anthropic")
    assert anthropic["status"] == "down"
    assert anthropic["detail"] == "Sin crédito en la API de Anthropic: recarga en la Console"
    alerts = (await client.get("/api/integrations/alerts", headers=auth)).json()
    assert [a["key"] for a in alerts] == ["assistant"]

    back = await scenario(client, auth, "integracion_restablecida")
    assert back["ok"]
    async with session_factory() as s:
        items = {i["key"]: i for i in await check_integrations(s)}
        assert items["anthropic"]["status"] != "down"
        assert await list_alerts(s) == []


async def test_anthropic_health_outside_demo_is_unchanged(client, auth, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from app.config import get_settings

    get_settings.cache_clear()
    health = (await client.get("/api/integrations/health", headers=auth)).json()
    anthropic = next(i for i in health if i["key"] == "anthropic")
    assert anthropic["status"] == "warn" and anthropic["detail"].startswith("Sin clave")


# 8. The board -----------------------------------------------------------------------------


async def test_board_is_seeded_across_columns_and_reset_cleans_it(
    demo_env, session_factory, queue, client, auth  # noqa: F811
):
    await demo_seed.seed(queue)
    async with session_factory() as s:
        tasks = (await s.execute(select(Task))).scalars().all()
        assert 4 <= len(tasks) <= 6
        assert {t.status.value for t in tasks} == {"todo", "doing", "review", "done"}
        assert all(t.assignee for t in tasks)
    board = await client.get("/api/board/tasks", headers=auth)
    assert board.status_code == 200 and len(board.json()["items"]) == len(tasks)

    await demo_seed.seed(queue)  # second call: nothing new
    async with session_factory() as s:
        assert len((await s.execute(select(Task))).scalars().all()) == len(tasks)

    await scenario(client, auth, "integracion_caida")
    async with session_factory() as s:
        await reset_demo(s)
        assert (await s.execute(select(Task))).scalars().all() == []
        assert await s.get(Setting, "demo_board") is None
        assert await list_alerts(s) == []  # the simulated red banner is gone too
    assert (await DemoStore().load())["reject"] == {}


@pytest.mark.parametrize("key", ["dropi_rechaza", "ciudad", "novedad_sin_respuesta"])
async def test_scenarios_leave_nothing_real_behind(demo_env, client, auth, session_factory, key):  # noqa: F811
    await scenario(client, auth, key)
    async with session_factory() as s:
        wamids = (await s.execute(select(Message.external_id).where(
            Message.direction == MessageDirection.OUTBOUND))).scalars().all()
        assert wamids and all(w.startswith("wamid.DEMO.") for w in wamids)
        phones = (await s.execute(select(Order.phone))).scalars().all()
        assert all(p.startswith("+573000000") for p in phones)
