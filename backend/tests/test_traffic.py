"""Traffic light: profit maths, level of each verdict and the pure light of an order."""

from app.models import OrderEvent, OrderStatus
from app.services.dropi import CarrierQuote, Fingerprint
from app.services.dropi_errors import DropiRejected
from app.services.risk import assess
from app.services.traffic import traffic_light
from tests.test_risk_dispatch import FakeDropi, load, settings
from tests.test_whatsapp import make_order

CHEAP = [CarrierQuote("COORDINADORA", 21730, 5)]


async def fresh(session_factory):
    return await load(session_factory, await make_order(session_factory))


async def test_clean_order_is_green_with_its_profit(session_factory):
    order = await fresh(session_factory)
    verdict = await assess(order, FakeDropi(CHEAP, Fingerprint(88, 12, "Segura")), settings())
    assert verdict.ok and verdict.level == "green"
    profit = verdict.data["profit"]
    # Candela costs 13.500 a unit (DROPI_PRODUCT_COST) and ships for 21.730
    units = sum(int(i["quantity"]) for i in order.raw["line_items"])
    assert profit["product_cost"] == 13500 * units and profit["freight"] == 21730
    assert profit["margin"] == round(float(order.total)) - 13500 * units - 21730
    assert profit["profile_known"] is True and profit["expected_profit"] > 0


async def test_unknown_buyer_gets_the_default_odds(session_factory):
    order = await fresh(session_factory)
    verdict = await assess(order, FakeDropi(CHEAP), settings())
    profit = verdict.data["profit"]
    assert profit["profile_known"] is False and profit["p_delivered"] == 70
    expected = 0.7 * profit["margin"] - 0.3 * profit["loss_if_returned"]
    assert abs(profit["expected_profit"] - round(expected)) <= 1


async def test_negative_expected_profit_is_red(session_factory):
    """Dropi asks more for freight than the order earns: not worth shipping (R7)."""
    order = await fresh(session_factory)
    cfg = settings(max_return_loss=100000, high_freight=100000)
    verdict = await assess(order, FakeDropi([CarrierQuote("ENVIA", 70000, 1)]), cfg)
    assert not verdict.ok and verdict.level == "red" and verdict.reason.startswith("R7")


async def test_thin_profit_is_yellow_but_still_ships(session_factory):
    order = await fresh(session_factory)
    cfg = settings(max_return_loss=100000, high_freight=100000)
    verdict = await assess(order, FakeDropi([CarrierQuote("X", 40000, 5)], Fingerprint(90, 5)), cfg)
    assert verdict.ok and verdict.level == "yellow"
    assert "ganancia esperada baja" in verdict.note


async def test_unknown_product_cost_is_a_yellow_warning(session_factory):
    order = await fresh(session_factory)
    cfg = settings(dropi_product_cost="{}")
    verdict = await assess(order, FakeDropi(CHEAP, Fingerprint(88, 12)), cfg)
    assert verdict.ok and verdict.level == "yellow"
    assert "rentabilidad sin verificar" in verdict.warning
    assert "profit" not in verdict.data


async def test_quote_failure_is_yellow(session_factory):
    order = await fresh(session_factory)
    verdict = await assess(order, FakeDropi(quote_error=DropiRejected("x", "x")), settings())
    assert verdict.ok and verdict.level == "yellow"


def add(order, type_, data):
    order.events.append(OrderEvent(type=type_, source="system", data=data))


async def test_light_follows_the_last_assessment(session_factory):
    order = await fresh(session_factory)
    assert traffic_light(order).level is None  # not assessed yet
    profit = {"margin": 39670, "expected_profit": 27000}
    add(order, "risk_assessed", {"ok": True, "level": "green", "profit": profit})
    light = traffic_light(order)
    assert (light.level, light.margin, light.expected_profit) == ("green", 39670, 27000)
    add(order, "risk_assessed", {"ok": False, "level": "red", "reason": "R3: 100%"})
    light = traffic_light(order)
    assert light.level == "red" and light.reason == "R3: 100%"


async def test_events_without_level_are_classified_from_the_reason(session_factory):
    order = await fresh(session_factory)
    add(order, "risk_assessed", {"ok": False, "reason": "R6: flete de $27.000"})
    assert traffic_light(order).level == "red"
    add(order, "risk_assessed", {"ok": False, "reason": "producto sin equivalente en Dropi"})
    assert traffic_light(order).level == "yellow"
    add(order, "risk_assessed", {"ok": True, "carrier": "ENVIA"})
    assert traffic_light(order).level == "green"


async def test_green_order_that_needs_a_human_is_yellow(session_factory):
    order = await fresh(session_factory)
    add(order, "risk_assessed", {"ok": True, "level": "green"})
    order.status, order.status_reason = OrderStatus.EXCEPTION, "Dropi sin saldo en la wallet"
    light = traffic_light(order)
    assert light.level == "yellow" and light.reason == "Dropi sin saldo en la wallet"


async def test_needs_info_without_assessment_is_yellow(session_factory):
    order = await fresh(session_factory)
    order.status, order.status_reason = OrderStatus.NEEDS_INFO, "R5: falta barrio"
    assert traffic_light(order).level == "yellow"


async def seed_lights(session_factory):
    """Three orders: one green, one red, one not assessed yet. Returns their ids by light."""
    ids = {}
    for n, (light, data) in enumerate((
        ("green", {"ok": True, "level": "green", "profit": {"margin": 40000,
                                                            "expected_profit": 30000}}),
        ("red", {"ok": False, "level": "red", "reason": "R3: 100% de devoluciones"}),
        (None, None),
    ), start=10):
        order_id = await make_order(session_factory, status=OrderStatus.AWAITING_CONFIRMATION,
                                    shopify_id=n)
        ids[light] = order_id
        if data:
            async with session_factory() as s:
                s.add(OrderEvent(order_id=order_id, type="risk_assessed", source="system",
                                 data=data))
                await s.commit()
    return ids


async def test_orders_api_returns_and_filters_the_light(client, session_factory, auth):
    ids = await seed_lights(session_factory)
    rows = (await client.get("/api/orders", headers=auth)).json()
    by_id = {r["id"]: r for r in rows}
    assert by_id[ids["green"]]["traffic"] == "green"
    green = by_id[ids["green"]]
    assert green["margin"] == 40000 and green["expected_profit"] == 30000
    assert by_id[ids["red"]]["traffic"] == "red"
    assert by_id[ids["red"]]["traffic_reason"] == "R3: 100% de devoluciones"
    assert by_id[ids[None]]["traffic"] is None
    only_red = (await client.get("/api/orders?traffic=red", headers=auth)).json()
    assert [r["id"] for r in only_red] == [ids["red"]]
    assert (await client.get("/api/orders?traffic=purple", headers=auth)).status_code == 422


async def test_summary_counts_open_orders_per_light(client, session_factory, auth):
    await seed_lights(session_factory)
    data = (await client.get("/api/orders/summary", headers=auth)).json()
    assert data["traffic_counts"] == {"green": 1, "yellow": 0, "red": 1}
