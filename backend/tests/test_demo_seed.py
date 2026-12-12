from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models import Message, Order, Setting
from app.services import demo_seed
from app.services.demo import DemoError, reset_demo
from tests.demo_support import demo_env  # noqa: F401

# The guion's 10 orders plus the two weeks of past sales for Métricas.
ALL_ORDERS = 10 + demo_seed.HISTORY_COUNT

EXPECTED = {
    "#9001": "awaiting_confirmation",
    "#9002": "needs_info",
    "#9003": "exception",
    "#9004": "awaiting_guide",
    "#9005": "in_transit",
    "#9006": "incident",
    "#9007": "at_office",
    "#9008": "delivered",
    "#9009": "exception",
    "#9010": "confirmed",
}


async def orders_by_name(session_factory):
    async with session_factory() as s:
        rows = (await s.execute(select(Order).options(selectinload(Order.events)))).scalars()
        return {o.shopify_name: o for o in rows}


async def test_seed_leaves_the_ten_states(demo_env, session_factory, queue):  # noqa: F811
    result = await demo_seed.seed(queue)
    assert result["created"] == 10
    assert result["orders"] == EXPECTED
    orders = await orders_by_name(session_factory)
    assert orders["#9003"].status_reason == (
        "R3: comprador con 82% de devoluciones (Riesgosa)"
        " · el cliente ya confirmó: decide si se despacha"
    )
    assert orders["#9009"].status_reason.startswith("posible duplicado de #9005 (Dropi 9")
    assert orders["#9010"].status_reason.startswith("Confirmar en Dropi: pedido 9")
    assert orders["#9006"].novelty_action["action"] == "reofrecer"
    sent = {
        name: [e.data["template"] for e in o.events if e.type == "notice_sent"]
        for name, o in orders.items()
    }
    assert "pedido_despachado" in sent["#9005"]
    assert "pedido_en_oficina" in sent["#9007"]
    assert any(t in sent["#9006"] for t in ("novedad_entrega", "direccion_no_encontrada"))
    assert "sale_a_reparto" in sent["#9008"]
    async with session_factory() as s:
        statuses = (await s.execute(select(Message.status).where(Message.direction == "outbound"))
                    ).scalars().all()
        assert statuses and set(statuses) <= {"delivered", "read"}


async def test_second_call_creates_nothing(demo_env, session_factory, queue):  # noqa: F811
    await demo_seed.seed(queue)
    again = await demo_seed.seed(queue)
    assert again["created"] == 0 and again["orders"] == EXPECTED
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Order))).scalar() == ALL_ORDERS


async def test_ensure_seeded_skips_when_there_are_orders(demo_env, session_factory, queue):  # noqa: F811
    assert await demo_seed.ensure_seeded(queue) is True
    assert await demo_seed.ensure_seeded(queue) is False
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Order))).scalar() == ALL_ORDERS


async def test_ensure_seeded_respects_the_flag(demo_env, monkeypatch, queue):  # noqa: F811
    monkeypatch.setenv("DEMO_SEED_ON_START", "false")
    from app.config import get_settings

    get_settings.cache_clear()
    assert await demo_seed.ensure_seeded(queue) is False


async def test_reset_then_seed_gives_the_same_result(demo_env, session_factory, queue):  # noqa: F811
    await demo_seed.seed(queue)
    async with session_factory() as s:
        assert await reset_demo(s) == ALL_ORDERS
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Order))).scalar() == 0
        assert (await s.execute(select(func.count()).select_from(Message))).scalar() == 0
        assert await s.get(Setting, "demo_dropi") is None
    assert (await demo_seed.seed(queue))["orders"] == EXPECTED


async def test_reset_refuses_when_real_orders_exist(demo_env, session_factory):  # noqa: F811
    from tests.test_whatsapp import make_order

    await make_order(session_factory)
    async with session_factory() as s:
        try:
            await reset_demo(s)
        except DemoError as exc:
            assert exc.status_code == 409
        else:
            raise AssertionError("reset should refuse")
        assert (await s.execute(select(func.count()).select_from(Order))).scalar() == 1
