"""Metrics: buckets, order split, per-line economics, campaign mapping, profit maths, API, job.

Every expected number is computed by hand in the comments next to it.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app import agent_mcp, worker
from app.config import Settings, get_settings
from app.models import AdSpendDaily, Order, OrderEvent, OrderStatus, Setting
from app.services import alerts, demo_seed, dropi_mcp, health, metrics
from app.services.board import BoardError
from tests.demo_support import demo_env  # noqa: F401

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)  # 10:00 in Bogotá, 10 Dec
START, END = date(2026, 12, 4), date(2026, 12, 10)
DAY = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)  # 07:00 in Bogotá, 8 Dec
CANDELA, POLO = 2106565, 2293984


def cfg(**kw) -> Settings:
    base = {
        "dropi_product_map": '{"candela": 2106565, "polo": 2293984}',
        "dropi_product_cost": '{"2106565": 13500, "2293984": 28000}',
        "dropi_variable_keys": "polo",
        "return_loss_factor": 1.0,
        "default_delivery_probability": 70,
        "meta_ads_token": "",
        "demo_mode": False,
    }
    return Settings(**{**base, **kw})


def item(title: str, price: int, qty: int = 1) -> dict:
    return {"title": title, "price": str(price), "quantity": qty}


CREMA = "Crema Candela 300 ml"
POLO_T = "Polo Piqué Premium"
_ids = iter(range(1, 10_000))


def mk_order(status=OrderStatus.DELIVERED, total=60000, items=None, at=DAY, is_test=False) -> Order:
    n = next(_ids)
    return Order(
        id=n, shopify_id=n, shopify_name=f"#{n}", status=status, total=total, is_test=is_test,
        quantity=1, created_at=at, raw={"line_items": items if items is not None
                                        else [item(CREMA, 60000)]},
    )


async def add_order(session_factory, freight=None, **kw) -> Order:
    order = mk_order(**kw)
    async with session_factory() as s:
        s.add(order)
        if freight is not None:
            s.add(OrderEvent(order_id=order.id, type="risk_assessed", source="system",
                             data={"profit": {"freight": freight}}))
        await s.commit()
    return order


async def report(session_factory, settings=None, start=START, end=END) -> dict:
    async with session_factory() as s:
        return await metrics.compute(s, settings or cfg(), start, end, now=NOW)


def by_key(rep: dict) -> dict:
    return {p["key"]: p for p in rep["products"]}


# --- buckets and pure helpers ---------------------------------------------------------------


def test_every_order_status_is_in_a_bucket():
    assert set(metrics.BUCKETS) == set(OrderStatus)
    assert {metrics.bucket_of(s) for s in OrderStatus} == {
        "cancelled", "test", "pre", "transit", "returned", "delivered"}


@pytest.mark.parametrize(("status", "bucket"), [
    (OrderStatus.CANCELLED, "cancelled"), (OrderStatus.TEST, "test"),
    (OrderStatus.RECEIVED, "pre"), (OrderStatus.VALIDATED, "pre"),
    (OrderStatus.NEEDS_INFO, "pre"), (OrderStatus.AWAITING_CONFIRMATION, "pre"),
    (OrderStatus.CONFIRMED, "pre"), (OrderStatus.EXCEPTION, "pre"),
    (OrderStatus.AWAITING_GUIDE, "pre"), (OrderStatus.DISPATCHED, "transit"),
    (OrderStatus.IN_TRANSIT, "transit"), (OrderStatus.AT_OFFICE, "transit"),
    (OrderStatus.INCIDENT, "transit"), (OrderStatus.RETURNING, "returned"),
    (OrderStatus.RETURNED, "returned"), (OrderStatus.DELIVERED, "delivered"),
])
def test_bucket_of_each_status(status, bucket):
    assert metrics.bucket_of(status) == bucket


def test_is_test_flag_wins_over_the_status():
    assert metrics.bucket_of(OrderStatus.DELIVERED, is_test=True) == "test"


def test_apportion_adds_up_exactly():
    assert metrics.apportion(100000, [60000, 40000]) == [60000, 40000]
    assert metrics.apportion(100, [1, 1, 1]) == [34, 33, 33]  # 33.33 each: remainder to the first
    assert metrics.apportion(12000, [0, 0]) == [6000, 6000]  # no prices: equal split
    assert metrics.apportion(10, []) == []
    assert sum(metrics.apportion(99999, [3, 7, 11])) == 99999


def test_split_mixed_order_by_line_never_mixes_products():
    # 1 candela at 60.000 + 2 polos at 20.000 = 100.000 listed; total 100.000; freight 12.000
    order = mk_order(total=100000, items=[item(CREMA, 60000), item(POLO_T, 20000, 2)])
    candela, polo = metrics.split_order(order, cfg(), freight=12000)
    assert (candela.key, candela.units, candela.revenue, candela.freight) == (
        "candela", 1, 60000, 7200)  # 60.000/100.000 of 12.000
    assert (polo.key, polo.units, polo.revenue, polo.freight) == ("polo", 2, 40000, 4800)
    assert candela.dropi_id == CANDELA and polo.dropi_id == POLO


def test_split_with_a_discount_splits_the_total_not_the_listed_prices():
    # listed 100.000, customer pays 90.000: 60 % and 40 % of 90.000
    order = mk_order(total=90000, items=[item(CREMA, 60000), item(POLO_T, 40000)])
    candela, polo = metrics.split_order(order, cfg(), freight=10000)
    assert (candela.revenue, polo.revenue) == (54000, 36000)
    assert (candela.freight, polo.freight) == (6000, 4000)


def test_unmapped_line_goes_to_otros_and_prices_missing_split_equally():
    order = mk_order(total=50000, items=[item("Gorra roja", 20000), item(CREMA, 30000)])
    other, candela = metrics.split_order(order, cfg(), freight=12000)
    assert (other.key, other.dropi_id, other.revenue, other.freight) == ("otros", None, 20000, 4800)
    assert (candela.key, candela.revenue, candela.freight) == ("candela", 30000, 7200)
    no_price = mk_order(total=80000, items=[{"title": CREMA, "quantity": 1},
                                            {"title": POLO_T, "quantity": 1}])
    first, second = metrics.split_order(no_price, cfg(), freight=12000)
    assert (first.revenue, second.revenue, first.freight, second.freight) == (
        40000, 40000, 6000, 6000)


def test_two_lines_of_the_same_product_merge_and_no_lines_is_otros():
    order = mk_order(total=100000, items=[item(CREMA, 30000), item(CREMA, 70000)])
    (only,) = metrics.split_order(order, cfg(), freight=12000)
    assert (only.key, only.units, only.revenue, only.freight) == ("candela", 2, 100000, 12000)
    (empty,) = metrics.split_order(mk_order(total=50000, items=[]), cfg(), freight=12000)
    assert (empty.key, empty.revenue) == ("otros", 50000)


def test_line_economics_cost_and_commission():
    split = metrics.Split("candela", CANDELA, units=2, revenue=60000, freight=7200)
    # cost 13.500 x 2 = 27.000; commission 10 % of 60.000 = 6.000
    assert metrics.line_economics(split, {CANDELA: 13500.0}, cfg(dropi_commission_pct=10)) == (
        27000, True, 6000)
    assert metrics.line_economics(split, {}, cfg()) == (0, False, 0)  # unknown cost counts as 0


def test_order_freight_prefers_the_last_assessment_then_the_default():
    assert metrics.order_freight({"profit": {"freight": 15000}}, cfg()) == (15000, False)
    assert metrics.order_freight({"freight": 9000}, cfg()) == (9000, False)  # no profit block
    assert metrics.order_freight(None, cfg()) == (12000, True)
    assert metrics.order_freight({}, cfg(metrics_default_freight=8000)) == (8000, True)


def test_lines_of_a_test_order_are_empty_and_the_day_is_the_bogota_date():
    assert metrics.build_lines(mk_order(is_test=True), None, {}, cfg()) == []
    late = datetime(2026, 12, 9, 4, 59, tzinfo=UTC)  # 23:59 on the 8th in Bogotá
    early = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)  # 00:00 on the 9th
    assert metrics.build_lines(mk_order(at=late), None, {}, cfg())[0].day == date(2026, 12, 8)
    assert metrics.build_lines(mk_order(at=early), None, {}, cfg())[0].day == date(2026, 12, 9)


# --- campaigns -------------------------------------------------------------------------------

REAL_CAMPAIGNS = [
    ("CAMPAÑA - CREMA CANDELA", "candela"),
    ("CANDELA - embudo dic", "candela"),
    ("Candela - ESCALADA", "candela"),
    ("CAMPAÑA - POLO NAVIDAD - presupuesto compartido", "polo"),
    ("CAMPAÑA - KIT FIGURA COMPLETA - nuevos anuncios", "kit figura"),
    ("CAMPAÑA_BLOOM_08/10/2026", "bloom"),
    ("OLLA_FREIDORA", "olla freidora"),
    ("CAMPAÑA_FAJA", metrics.UNASSIGNED),
    ("C01 · Lanzamiento · Aspiradora", metrics.UNASSIGNED),
]


@pytest.mark.parametrize(("name", "key"), REAL_CAMPAIGNS)
def test_real_campaign_names_map_to_their_product(name, key):
    settings = Settings(demo_mode=False)  # the real product map and default aliases
    keys = list(settings.product_map)
    assert set(keys) == {"candela", "bloom", "olla freidora", "kit figura", "polo"}
    got, source = metrics.campaign_key("1", name, {}, settings.campaign_aliases, keys)
    assert got == key
    assert source == ("none" if key == metrics.UNASSIGNED else "auto")


def test_manual_beats_auto_ignore_and_stale_overrides():
    settings = cfg()
    keys, aliases = list(settings.product_map), settings.campaign_aliases
    name = "CAMPAÑA - CREMA CANDELA"
    assert metrics.campaign_key("1", name, {"1": "polo"}, aliases, keys) == ("polo", "manual")
    assert metrics.campaign_key("1", name, {"1": "ignore"}, aliases, keys) == ("ignore", "manual")
    assert metrics.campaign_key("1", name, {"2": "polo"}, aliases, keys) == ("candela", "auto")
    # an override that names a product that no longer exists falls back to the name
    assert metrics.campaign_key("1", name, {"1": "luna"}, aliases, keys) == ("candela", "auto")
    # a name that matches two products is ambiguous: unassigned until the owner decides
    assert metrics.campaign_key("1", "Candela y Polo", {}, aliases, keys) == (
        "sin_asignar", "none")


def test_aliases_only_for_products_in_the_map():
    assert set(cfg().campaign_aliases) == {"candela", "polo"}


# --- the report: hand-computed ---------------------------------------------------------------


async def seed_scenario(session_factory):
    """Orders of 8 Dec (all 60.000 candela unless noted, freight from the risk assessment):
    A delivered, B returned, C in transit, D cancelled, H awaiting confirmation (freight 15.000
    each); E delivered, mixed candela 60.000 + polo 40.000, no assessment (freight 12.000
    estimated); F delivered polo 50.000 (freight 10.000); G is a test order."""
    await add_order(session_factory, 15000, status=OrderStatus.DELIVERED)  # A
    await add_order(session_factory, 15000, status=OrderStatus.RETURNED)  # B
    await add_order(session_factory, 15000, status=OrderStatus.IN_TRANSIT)  # C
    await add_order(session_factory, 15000, status=OrderStatus.CANCELLED)  # D
    await add_order(session_factory, None, total=100000, status=OrderStatus.DELIVERED,  # E
                    items=[item(CREMA, 60000), item(POLO_T, 40000)])
    await add_order(session_factory, 10000, total=50000, status=OrderStatus.DELIVERED,  # F
                    items=[item(POLO_T, 50000)])
    await add_order(session_factory, 15000, status=OrderStatus.DELIVERED, is_test=True)  # G
    await add_order(session_factory, 15000, status=OrderStatus.AWAITING_CONFIRMATION)  # H
    async with session_factory() as s:
        day = date(2026, 12, 8)
        s.add_all([
            AdSpendDaily(day=day, campaign_id="111", campaign_name="CAMPAÑA - CREMA CANDELA",
                         spend=20000, impressions=10000, reach=8000, clicks=300, link_clicks=180,
                         landing_views=150, checkouts=20, meta_purchases=4,
                         meta_purchase_value=240000),
            AdSpendDaily(day=day, campaign_id="222", campaign_name="POLO NAVIDAD", spend=5000),
            AdSpendDaily(day=day, campaign_id="333", campaign_name="C01 · Lanzamiento · Aspiradora",
                         spend=7000),
            AdSpendDaily(day=day, campaign_id="444", campaign_name="Prueba interna", spend=99999),
            Setting(key=metrics.CAMPAIGN_SETTING, value={"444": "ignore"}),
        ])
        await s.commit()


async def test_candela_numbers_by_hand(session_factory):
    await seed_scenario(session_factory)
    c = by_key(await report(session_factory))["candela"]
    # orders A, B, C, E, H = 5 (D cancelled, G test); revenue 5 x 60.000 = 300.000
    assert (c["orders"], c["cancelled"], c["revenue"], c["units"]) == (5, 1, 300000, 5)
    assert (c["delivered"], c["returned"], c["in_transit"], c["pending"], c["shipped"]) == (
        2, 1, 1, 1, 4)
    assert c["revenue_delivered"] == 120000 and c["aov"] == 60000
    # margin A = 60.000 - 13.500 - 15.000 = 31.500; margin E (candela line) = 60.000 - 13.500
    # - 7.200 = 39.300; delivered margin 70.800; return loss of B = 15.000
    assert c["margin_delivered"] == 70800 and c["return_losses"] == 15000
    assert c["spend"] == 20000
    assert c["profit_real"] == 70800 - 15000 - 20000 == 35800
    # p = 2 delivered / 3 closed; open C and H: 2/3 x 31.500 - 1/3 x 15.000 = 16.000 each
    assert c["profit_projected"] == 35800 + 2 * 16000 == 67800
    # percentages, not fractions (0-100, one decimal)
    assert c["effectiveness"] == 66.7 and c["return_rate"] == 33.3
    assert c["cancel_rate"] == 16.7  # 1 / (5 + 1)
    assert c["ctr"] == 1.8 and c["conversion_rate"] == 2.8  # 180 / 10.000 ; 5 / 180
    assert (c["cpa_order"], c["cpa_shipped"], c["cpa_delivered"]) == (4000, 5000, 10000)
    assert c["roas_real"] == 6.0 and c["profit_per_delivered"] == 17900
    # avg margin (31.500 x 4 + 39.300) / 5 = 33.060; avg loss (15.000 x 4 + 7.200) / 5 = 13.440
    # break-even = 2/3 x 33.060 - 1/3 x 13.440 = 22.040 - 4.480 (p back to a fraction)
    assert c["breakeven_cpa"] == 17560
    assert c["verdict"] == "escalar"  # 4.000 < 0.8 x 17.560


async def test_meta_side_of_a_product(session_factory):
    await seed_scenario(session_factory)
    c = by_key(await report(session_factory))["candela"]
    assert (c["impressions"], c["reach"], c["clicks"], c["link_clicks"]) == (10000, 8000, 300, 180)
    assert (c["landing_views"], c["checkouts"], c["meta_purchases"]) == (150, 20, 4)
    assert c["frequency"] == 1.25 and c["cpm"] == 2000  # 20.000 / 10.000 x 1.000
    assert c["cpc"] == 111 and c["meta_cpa"] == 5000  # 20.000 / 180 ; 20.000 / 4
    assert c["meta_roas"] == 12.0  # 240.000 / 20.000


async def test_polo_numbers_by_hand_and_products_never_mix(session_factory):
    await seed_scenario(session_factory)
    p = by_key(await report(session_factory))["polo"]
    # E polo line: 40.000 - 28.000 - 4.800 = 7.200; F: 50.000 - 28.000 - 10.000 = 12.000
    assert (p["orders"], p["revenue"], p["units"], p["delivered"], p["returned"]) == (
        2, 90000, 2, 2, 0)
    assert p["margin_delivered"] == 19200 and p["spend"] == 5000
    assert p["profit_real"] == p["profit_projected"] == 14200
    assert p["effectiveness"] == 100.0 and p["return_rate"] == 0.0
    assert p["cpa_delivered"] == 2500 and p["roas_real"] == 18.0
    # avg margin 9.600, avg loss 7.400, p = 1 -> break-even 9.600
    assert p["breakeven_cpa"] == 9600
    assert p["impressions"] == 0 and p["ctr"] is None  # nothing of candela's ads leaks here


async def test_totals_count_orders_once_and_subtract_unassigned_spend(session_factory):
    await seed_scenario(session_factory)
    rep = await report(session_factory)
    t = rep["totals"]
    # A, B, C, E, F, H = 6 orders (E is split in two products but is ONE order)
    assert (t["orders"], t["cancelled"], t["revenue"]) == (6, 1, 390000)
    assert (t["delivered"], t["returned"], t["in_transit"], t["pending"], t["shipped"]) == (
        3, 1, 1, 1, 5)
    # spend 20.000 + 5.000 + 7.000 (unassigned); the ignored 99.999 is out everywhere
    assert t["spend"] == 32000
    assert t["margin_delivered"] == 90000 and t["return_losses"] == 15000
    assert t["profit_real"] == 90000 - 15000 - 32000 == 43000
    assert t["profit_projected"] == 43000 + 32000 == 75000
    assert t["effectiveness"] == 75.0
    assert rep["unassigned"] == {"spend": 7000, "campaigns": 1}
    assert any("sin producto" in w for w in rep["data_quality"]["warnings"])
    # the products add up to the totals except for the unassigned spend
    prods = by_key(rep)
    assert sum(p["profit_real"] for p in prods.values()) == t["profit_real"] + 7000
    assert sum(p["revenue"] for p in prods.values()) == t["revenue"]
    assert sum(p["spend"] for p in prods.values()) == t["spend"] - 7000


async def test_report_shape_sorting_campaigns_and_daily(session_factory):
    await seed_scenario(session_factory)
    rep = await report(session_factory)
    assert rep["period"] == {"from": "2026-12-04", "to": "2026-12-10", "days": 7}
    assert rep["product_keys"] == ["candela", "polo"]
    assert [p["key"] for p in rep["products"]] == ["candela", "polo"]  # spend desc
    assert {"verdict", "verdict_reason", "name"} <= set(rep["products"][0])
    assert rep["products"][0]["name"] == "Crema Candela"
    by_id = {c["id"]: c for c in rep["campaigns"]}
    assert by_id["111"]["product_key"] == "candela" and by_id["111"]["source"] == "auto"
    assert by_id["333"]["product_key"] == "sin_asignar" and by_id["333"]["source"] == "none"
    assert by_id["444"]["product_key"] == "ignore" and by_id["444"]["source"] == "manual"
    assert by_id["111"]["ctr"] == 1.8 and by_id["111"]["cpm"] == 2000
    assert by_id["111"]["cpc"] == 111 and by_id["111"]["meta_cpa"] == 5000
    assert len(rep["daily"]) == 7
    day = next(d for d in rep["daily"] if d["date"] == "2026-12-08")
    assert day == {"date": "2026-12-08", "spend": 32000, "orders": 6, "delivered": 3,
                   "returned": 1, "revenue": 390000, "profit_real": 43000}
    assert all(d["orders"] == 0 and d["spend"] == 0 for d in rep["daily"] if d is not day)
    assert rep["data_quality"]["estimated_freight_orders"] == 1  # only E has no assessment
    assert rep["data_quality"]["missing_cost_orders"] == 0
    assert rep["sources"]["orders_last_at"] is not None
    assert rep["sources"]["meta_configured"] is False


async def test_missing_cost_and_estimated_freight_are_counted(session_factory, monkeypatch):
    monkeypatch.setattr(dropi_mcp, "_COST_CACHE", {})
    await add_order(session_factory, None, status=OrderStatus.DELIVERED)
    rep = await report(session_factory, cfg(dropi_product_cost="{}"))
    c = by_key(rep)["candela"]
    assert rep["data_quality"]["missing_cost_orders"] == 1
    assert rep["data_quality"]["estimated_freight_orders"] == 1
    assert c["margin_delivered"] == 60000 - 0 - 12000  # unknown cost counts as 0
    assert any("sin costo" in w for w in rep["data_quality"]["warnings"])
    assert any("flete" in w for w in rep["data_quality"]["warnings"])


async def test_catalog_cost_is_used_only_when_the_cost_map_lacks_it(session_factory, monkeypatch):
    monkeypatch.setattr(dropi_mcp, "_COST_CACHE", {CANDELA: (20000.0, 0.0), POLO: (1.0, 0.0)})
    await add_order(session_factory, 10000, status=OrderStatus.DELIVERED)
    only_polo = cfg(dropi_product_cost='{"2293984": 28000}')
    c = by_key(await report(session_factory, only_polo))["candela"]
    assert c["margin_delivered"] == 60000 - 20000 - 10000  # catalog cost for candela
    both = cfg()
    assert by_key(await report(session_factory, both))["candela"]["margin_delivered"] == (
        60000 - 13500 - 10000)  # our own cost wins


async def test_cohort_by_bogota_date_at_the_day_boundary(session_factory):
    late = datetime(2026, 12, 9, 4, 59, tzinfo=UTC)  # 8 Dec 23:59 Bogotá
    early = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)  # 9 Dec 00:00 Bogotá
    await add_order(session_factory, 10000, at=late)
    await add_order(session_factory, 10000, at=early)
    the_8th = await report(session_factory, start=date(2026, 12, 8), end=date(2026, 12, 8))
    the_9th = await report(session_factory, start=date(2026, 12, 9), end=date(2026, 12, 9))
    assert the_8th["totals"]["orders"] == 1 and the_9th["totals"]["orders"] == 1
    both = await report(session_factory, start=date(2026, 12, 8), end=date(2026, 12, 9))
    assert both["totals"]["orders"] == 2 and both["totals"]["revenue"] == 120000


async def test_spend_belongs_to_the_meta_day_not_the_order_day(session_factory):
    await add_order(session_factory, 10000, status=OrderStatus.DELIVERED)  # 8 Dec
    async with session_factory() as s:
        s.add(AdSpendDaily(day=date(2026, 12, 7), campaign_id="1", campaign_name="Candela",
                           spend=8000))
        await s.commit()
    rep = await report(session_factory)
    assert {d["date"]: d["spend"] for d in rep["daily"]}["2026-12-07"] == 8000
    only_8th = await report(session_factory, start=date(2026, 12, 8), end=date(2026, 12, 8))
    assert only_8th["totals"]["spend"] == 0 and only_8th["totals"]["orders"] == 1


async def test_manual_assignment_moves_the_spend(session_factory):
    async with session_factory() as s:
        s.add_all([
            AdSpendDaily(day=date(2026, 12, 8), campaign_id="9", campaign_name="CAMPAÑA_FAJA",
                         spend=10000),
            Setting(key=metrics.CAMPAIGN_SETTING, value={"9": "polo"}),
        ])
        await s.commit()
    rep = await report(session_factory)
    assert by_key(rep)["polo"]["spend"] == 10000 and by_key(rep)["candela"]["spend"] == 0
    assert rep["unassigned"] == {"spend": 0, "campaigns": 0}
    assert rep["campaigns"][0]["source"] == "manual"


async def test_empty_database_gives_nulls_never_zero_divisions(session_factory):
    rep = await report(session_factory)
    t = rep["totals"]
    assert t["orders"] == 0 and t["spend"] == 0 and t["profit_real"] == 0
    for key in ("frequency", "ctr", "cpm", "cpc", "meta_cpa", "meta_roas", "aov", "cancel_rate",
                "effectiveness", "return_rate", "conversion_rate", "cpa_order", "cpa_shipped",
                "cpa_delivered", "roas_real", "profit_per_delivered", "breakeven_cpa"):
        assert t[key] is None, key
    assert {p["verdict"] for p in rep["products"]} == {"sin datos"}
    assert any("Meta no está conectado" in w for w in rep["data_quality"]["warnings"])


async def test_every_metric_key_is_present_in_totals_and_products(session_factory):
    rep = await report(session_factory)
    keys = {
        "spend", "impressions", "reach", "frequency", "clicks", "link_clicks", "landing_views",
        "checkouts", "meta_purchases", "meta_purchase_value", "ctr", "cpm", "cpc", "meta_cpa",
        "meta_roas", "orders", "cancelled", "revenue", "units", "aov", "shipped", "in_transit",
        "pending", "delivered", "returned", "revenue_delivered", "cancel_rate", "effectiveness",
        "return_rate", "conversion_rate", "cpa_order", "cpa_shipped", "cpa_delivered",
        "margin_delivered", "return_losses", "profit_real", "profit_projected", "roas_real",
        "profit_per_delivered", "breakeven_cpa",
    }
    assert keys <= set(rep["totals"]) and keys <= set(rep["products"][0])


async def test_default_probability_applies_without_closed_orders(session_factory):
    # one order in transit, nothing closed: p = 70 % -> 0.7 x 31.500 - 0.3 x 15.000 = 17.550
    await add_order(session_factory, 15000, status=OrderStatus.IN_TRANSIT)
    c = by_key(await report(session_factory))["candela"]
    assert c["effectiveness"] is None and c["profit_real"] == 0
    assert c["profit_projected"] == 17550
    # breakeven = 0.7 x 31.500 - 0.3 x 15.000 as well
    assert c["breakeven_cpa"] == 17550


async def test_old_closed_orders_do_not_count_for_the_probability(session_factory):
    old = NOW - timedelta(days=61)
    await add_order(session_factory, 15000, status=OrderStatus.RETURNED, at=old)
    await add_order(session_factory, 15000, status=OrderStatus.IN_TRANSIT)
    c = by_key(await report(session_factory))["candela"]
    assert c["profit_projected"] == 17550  # the return of 61 days ago is outside the window


def test_verdicts():
    base = {"spend": 0, "orders": 0, "profit_projected": 0, "cpa_order": None,
            "breakeven_cpa": None}
    assert metrics.verdict(base)[0] == "sin datos"
    scale = {**base, "spend": 1000, "orders": 2, "profit_projected": 5000, "cpa_order": 500,
             "breakeven_cpa": 1000}
    assert metrics.verdict(scale)[0] == "escalar"  # 500 < 800
    assert metrics.verdict({**scale, "cpa_order": 800})[0] == "mantener"  # not under 0.8 x
    assert metrics.verdict({**scale, "profit_projected": 0, "cpa_order": 900})[0] == "mantener"
    assert metrics.verdict({**scale, "profit_projected": -1})[0] == "revisar"
    assert metrics.verdict({**base, "orders": 1, "profit_projected": -500})[0] == "sin datos"
    assert metrics.verdict({**scale, "spend": 0, "cpa_order": 0})[0] == "mantener"  # no ad spend
    assert all(metrics.verdict(m)[1] for m in (base, scale))


def test_parse_range():
    today = date(2026, 12, 10)
    assert metrics.parse_range(None, None, today) == (date(2026, 12, 4), today)
    assert metrics.parse_range("2026-12-01", "2026-12-03", today) == (
        date(2026, 12, 1), date(2026, 12, 3))
    with pytest.raises(ValueError, match="AAAA-MM-DD"):
        metrics.parse_range("10/12/2026", None, today)
    with pytest.raises(ValueError, match="posterior"):
        metrics.parse_range("2026-12-05", "2026-12-01", today)
    with pytest.raises(ValueError, match="máximo"):
        metrics.parse_range("2025-01-01", "2026-12-01", today)


# --- API ---------------------------------------------------------------------------------------


@pytest.fixture
def settings_override(client):
    from app.main import app

    app.dependency_overrides[get_settings] = lambda: cfg()
    yield
    app.dependency_overrides.pop(get_settings, None)


async def test_api_requires_a_token(client):
    assert (await client.get("/api/metrics")).status_code == 401
    assert (await client.put("/api/metrics/campaigns/1", json={"product_key": None})
            ).status_code == 401
    assert (await client.post("/api/metrics/sync")).status_code == 401


async def test_api_contract_shape(client, auth, settings_override, session_factory):
    await seed_scenario(session_factory)
    r = await client.get("/api/metrics", params={"from": "2026-12-04", "to": "2026-12-10"},
                         headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"period", "sources", "totals", "products", "unassigned", "campaigns",
                         "daily", "data_quality", "notes", "product_keys"}
    assert set(body["sources"]) == {"meta_configured", "meta_synced_at", "dropi_synced_at",
                                    "orders_last_at"}
    assert set(body["data_quality"]) == {"missing_cost_orders", "estimated_freight_orders",
                                         "unmapped_lines", "warnings"}
    assert set(body["campaigns"][0]) == {"id", "name", "product_key", "source", "spend",
                                         "impressions", "link_clicks", "meta_purchases", "ctr",
                                         "cpm", "cpc", "meta_cpa"}
    assert set(body["daily"][0]) == {"date", "spend", "orders", "delivered", "returned",
                                     "revenue", "profit_real"}
    assert body["notes"] == ["El alcance y la frecuencia son aproximados al sumar varios días."]


async def test_api_default_period_is_the_last_seven_days(client, auth, settings_override):
    body = (await client.get("/api/metrics", headers=auth)).json()
    assert body["period"]["days"] == 7 and body["period"]["to"] == body["daily"][-1]["date"]


async def test_api_rejects_bad_dates(client, auth, settings_override):
    for params in ({"from": "2026-12-10", "to": "2026-12-01"}, {"from": "ayer"},
                   {"from": "2020-01-01", "to": "2026-12-01"}):
        assert (await client.get("/api/metrics", params=params, headers=auth)
                ).status_code == 422


async def test_put_override_validates_and_saves(client, auth, settings_override, session_factory):
    async with session_factory() as s:
        s.add(AdSpendDaily(day=date(2026, 12, 8), campaign_id="55", campaign_name="CAMPAÑA_FAJA",
                           spend=1000))
        await s.commit()
    url = "/api/metrics/campaigns/55"
    bad = await client.put(url, json={"product_key": "luna"}, headers=auth)
    assert bad.status_code == 422 and "luna" in bad.json()["detail"]
    ok = await client.put(url, json={"product_key": "polo"}, headers=auth)
    assert ok.json() == {"campaign_id": "55", "product_key": "polo", "source": "manual"}
    ignored = await client.put(url, json={"product_key": "ignore"}, headers=auth)
    assert ignored.json()["product_key"] == "ignore"
    removed = await client.put(url, json={"product_key": None}, headers=auth)
    assert removed.json() == {"campaign_id": "55", "product_key": "sin_asignar", "source": "none"}
    async with session_factory() as s:
        assert (await s.get(Setting, metrics.CAMPAIGN_SETTING)).value == {}


async def test_put_null_returns_to_the_automatic_match(client, auth, settings_override,
                                                       session_factory):
    async with session_factory() as s:
        s.add(AdSpendDaily(day=date(2026, 12, 8), campaign_id="56",
                           campaign_name="Candela - ESCALADA", spend=1000))
        await s.commit()
    await client.put("/api/metrics/campaigns/56", json={"product_key": "polo"}, headers=auth)
    back = await client.put("/api/metrics/campaigns/56", json={"product_key": None}, headers=auth)
    assert back.json() == {"campaign_id": "56", "product_key": "candela", "source": "auto"}


async def test_sync_enqueues_one_job_per_minute(client, auth, queue):
    r = await client.post("/api/metrics/sync", headers=auth)
    assert r.json() == {"queued": True}
    function, args, job_id = queue.jobs[0]
    assert function == "sync_meta_insights" and args == ()
    assert job_id.startswith("meta_sync:manual:") and len(job_id.split(":")[-1]) == 12


# --- worker job, health, alerts ------------------------------------------------------------------


def test_worker_registers_the_job_hourly_at_minute_25():
    assert worker.sync_meta_insights in worker.WorkerSettings.functions
    job = next(c for c in worker.WorkerSettings.cron_jobs if c.name == "sync_meta_insights")
    assert job.minute == 25 and job.hour is None
    assert len(worker.WorkerSettings.functions) == 19
    assert len(worker.WorkerSettings.cron_jobs) == 13
    assert any(c.name == "requeue_received" for c in worker.WorkerSettings.cron_jobs)


async def test_job_is_skipped_quietly_when_meta_is_not_configured(monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: cfg(meta_ads_token=""))

    async def boom(*a, **k):
        raise AssertionError("must not be called")

    monkeypatch.setattr(alerts, "raise_alert", boom)
    assert await worker.sync_meta_insights({}) == "skipped"


async def test_job_failure_raises_an_alert_without_the_token_and_success_clears_it(
        monkeypatch, session_factory):
    from app.services import meta_ads

    token = "EAAB-super-secret"
    settings = cfg(meta_ads_token=token)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    raised, cleared = [], []

    async def fake_raise(key, message, **kw):
        raised.append((key, message))

    async def fake_clear(key, **kw):
        cleared.append(key)

    monkeypatch.setattr(worker, "raise_alert", fake_raise)
    monkeypatch.setattr(worker, "clear_alert", fake_clear)

    async def failing(session, settings, *a, **k):
        raise meta_ads.MetaAdsError(f"Meta respondió con error 500: access_token={token}")

    monkeypatch.setattr(meta_ads, "sync", failing)
    assert await worker.sync_meta_insights({}) == "error"
    assert raised and raised[0][0] == "meta" and token not in raised[0][1] and not cleared

    async def working(session, settings, *a, **k):
        return 12

    monkeypatch.setattr(meta_ads, "sync", working)
    assert await worker.sync_meta_insights({}) == "ok"
    assert cleared == ["meta"]


async def test_health_meta_ads_check(session_factory):
    now = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)

    async def item(settings):
        async with session_factory() as s:
            return await health._meta_ads(s, settings, now)

    assert (await item(cfg()))["status"] == "warn"  # no token
    on = cfg(meta_ads_token="x")
    assert (await item(on))["status"] == "warn"  # never synced
    async with session_factory() as s:
        stamp = (now - timedelta(minutes=50)).isoformat()
        s.add(Setting(key="meta_synced_at", value={"at": stamp}))
        await s.commit()
    fresh = await item(on)
    assert fresh["status"] == "ok" and "hace 50 min" in fresh["detail"]
    async with session_factory() as s:
        (await s.get(Setting, "meta_synced_at")).value = {
            "at": (now - timedelta(hours=3)).isoformat()}
        await s.commit()
    assert (await item(on))["status"] == "down"
    assert health.ALERT_KEYS["meta_ads"] == "meta" and "meta" in alerts.TITLES


# --- agent tool and demo -----------------------------------------------------------------------


async def test_agent_tool_returns_the_report_and_rejects_bad_dates(monkeypatch, session_factory):
    monkeypatch.setattr(agent_mcp, "SessionLocal", session_factory)
    monkeypatch.setattr(agent_mcp, "get_settings", lambda: cfg())
    rep = await agent_mcp.ver_metricas(desde="2026-12-01", hasta="2026-12-03")
    assert rep["period"] == {"from": "2026-12-01", "to": "2026-12-03", "days": 3}
    assert (await agent_mcp.ver_metricas())["period"]["days"] == 7
    with pytest.raises(BoardError, match="AAAA-MM-DD"):
        await agent_mcp.ver_metricas(desde="ayer")


async def test_demo_seed_adds_fourteen_days_of_spend_once(demo_env, session_factory):  # noqa: F811
    assert await demo_seed.seed_ad_spend() == 14 * 4
    assert await demo_seed.seed_ad_spend() == 0  # idempotent
    async with session_factory() as s:
        rows = (await s.execute(select(AdSpendDaily))).scalars().all()
        assert len({r.day for r in rows}) == 14
        assert await s.get(Setting, "meta_synced_at") is not None
        today = datetime.now(UTC).astimezone(metrics.BOGOTA).date()
        rep = await metrics.compute(s, Settings(demo_mode=True), today - timedelta(days=13), today)
    prods = by_key(rep)
    assert prods["candela"]["spend"] > 0 and prods["bloom"]["spend"] > 0
    assert prods["olla freidora"]["spend"] > 0
    assert rep["unassigned"]["campaigns"] == 1 and rep["unassigned"]["spend"] > 0
    assert rep["totals"]["spend"] == sum(p["spend"] for p in rep["products"]) + (
        rep["unassigned"]["spend"])
