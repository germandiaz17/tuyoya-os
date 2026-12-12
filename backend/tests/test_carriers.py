"""Carrier study: names, shrinkage, the choice policy, metrics, the sync, the API and the worker."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import worker
from app.config import Settings
from app.models import CarrierOutcome, Order, OrderStatus, Setting
from app.services import carriers
from app.services.carriers import (
    CarrierScores,
    Outcome,
    Tally,
    build_scores,
    carrier_metrics,
    normalize_carrier,
    normalize_place,
    rank_quotes,
    shrink,
    smoothed,
)
from app.services.demo_seed import HISTORY_CITIES, history_records
from app.services.dropi import CarrierQuote, Fingerprint, NullDropi
from app.services.dropi_errors import DropiUnavailable
from app.services.dropi_mcp import McpDropi, McpToolResult
from app.services.risk import assess, choose_carrier, pick_carrier
from tests.demo_support import demo_env  # noqa: F401
from tests.test_risk_dispatch import FakeDropi, load, settings
from tests.test_whatsapp import make_order

PRIOR = 0.70
K = 8.0


def cfg(**kw) -> Settings:
    base = {"default_delivery_probability": 70, "carrier_prior_strength": 8.0,
            "carrier_p_tie": 3.0, "carrier_policy": "entrega", "return_loss_factor": 1.0,
            "demo_mode": False}
    base.update(kw)
    return Settings(**base)


def scores_of(national=None, department=None, city=None) -> CarrierScores:
    return CarrierScores(
        {k: Tally(*v) for k, v in (national or {}).items()},
        {k: Tally(*v) for k, v in (department or {}).items()},
        {k: Tally(*v) for k, v in (city or {}).items()},
    )


def dest(city="Ibagué", department="Tolima", total=89900, **kw) -> Order:
    kw.setdefault("address1", "Calle 1")
    return Order(city=city, department=department, total=Decimal(total), address2="", **kw)


# --- names ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("Interrapidísimo", "INTERRAPIDISIMO"), ("INTER RAPIDISIMO", "INTERRAPIDISIMO"),
    ("interrapidisimo ", "INTERRAPIDISIMO"), ("Interapidisimo", "INTERRAPIDISIMO"),
    ("ENVÍA", "ENVIA"), ("Envia", "ENVIA"), ("envía colvanes", "ENVIA"),
    ("Coordinadora Mercantil", "COORDINADORA"), ("Servientrega S.A.", "SERVIENTREGA"),
    ("tcc", "TCC"), ("Veloces", "VELOCES"), ("Deprisa", "DEPRISA"),
    ("99 Minutos", "99 MINUTOS"), ("", ""), (None, ""),
])
def test_normalize_carrier(raw, expected):
    assert normalize_carrier(raw) == expected


def test_normalize_place():
    assert normalize_place("Bogotá D.C.") == "BOGOTA"
    assert normalize_place("  San  José del Guaviare ") == "SAN JOSE DEL GUAVIARE"
    assert normalize_place(None) == ""


# --- shrinkage math (hand-computed) -----------------------------------------------------------


def test_shrink_hand_numbers():
    assert shrink(2, 2, PRIOR, K) == pytest.approx((2 + 8 * 0.7) / 10)  # 0.76
    assert shrink(80, 100, PRIOR, K) == pytest.approx(85.6 / 108)  # 0.79259...
    assert shrink(0, 0, PRIOR, K) == pytest.approx(PRIOR)  # no data: the prior itself
    assert shrink(0, 4, PRIOR, K) == pytest.approx(5.6 / 12)  # 0.46667


def test_national_then_department_then_city_chain():
    s = scores_of({"ENVIA": (2, 2)}, {("ENVIA", "TOLIMA"): (3, 4)}, {("ENVIA", "IBAGUE"): (1, 1)})
    national = (2 + 8 * 0.7) / 10  # 0.76
    department = (3 + 8 * national) / 12  # 0.756667
    city = (1 + 8 * department) / 9  # 0.783704
    got = smoothed(s, "Envía", "Ibagué", "Tolima", PRIOR, K)
    assert (got.level, got.sample) == ("ciudad", 1) and got.p == pytest.approx(city)
    got = smoothed(s, "ENVIA", "Honda", "Tolima", PRIOR, K)  # city without data: department
    assert (got.level, got.sample) == ("departamento", 4) and got.p == pytest.approx(department)
    got = smoothed(s, "ENVIA", "Cali", "Valle", PRIOR, K)  # department without data: national
    assert (got.level, got.sample) == ("nacional", 2) and got.p == pytest.approx(national)
    got = smoothed(s, "ENVIA", "Cali", "", PRIOR, K)  # department unknown: national too
    assert got.level == "nacional" and got.p == pytest.approx(national)


def test_carrier_without_data_gets_the_prior():
    got = smoothed(scores_of({"ENVIA": (9, 10)}), "NUEVA", "Cali", "Valle", PRIOR, K)
    assert (got.p, got.level, got.sample) == (PRIOR, "previo", 0)


def test_city_data_without_department_data_still_shrinks_to_national():
    s = scores_of({"TCC": (5, 10)}, city={("TCC", "HONDA"): (1, 2)})
    national = (5 + 5.6) / 18
    assert smoothed(s, "TCC", "Honda", "Tolima", PRIOR, K).p == pytest.approx(
        (1 + 8 * national) / 10)


def test_build_scores_counts_closed_only_and_keeps_unknown_department_out():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    rows = [
        Outcome("ENVIA", "IBAGUE", "TOLIMA", "delivered", now),
        Outcome("ENVIA", "IBAGUE", "TOLIMA", "returned", now),
        Outcome("ENVIA", "HONDA", None, "delivered", now),
        Outcome("ENVIA", "HONDA", "TOLIMA", "in_flight", now),
        Outcome("ENVIA", "HONDA", "TOLIMA", "cancelled", now),
        Outcome("", "HONDA", "TOLIMA", "delivered", now),
    ]
    s = build_scores(rows)
    assert s.national == {"ENVIA": Tally(2, 3)}
    assert s.department == {("ENVIA", "TOLIMA"): Tally(1, 2)}
    assert s.city == {("ENVIA", "IBAGUE"): Tally(1, 2), ("ENVIA", "HONDA"): Tally(1, 1)}
    assert build_scores([]).empty and not s.empty


# --- rank_quotes: the policy ------------------------------------------------------------------


def names(ranked):
    return [r.carrier for r in ranked]


def test_small_sample_does_not_beat_a_large_one():
    s = scores_of({"A": (2, 2), "B": (80, 100)})
    ranked = rank_quotes(dest(), [CarrierQuote("A", 15000, 1), CarrierQuote("B", 15000, 2)],
                         s, cfg(), goods_cost=20000)
    assert names(ranked) == ["B", "A"]
    assert ranked[0].p == pytest.approx(85.6 / 108) and ranked[1].p == pytest.approx(0.76)
    assert ranked[0].level == "nacional" and ranked[0].sample == 100


def test_entrega_prefers_the_highest_p_even_if_it_costs_more():
    s = scores_of({"BARATA": (50, 100), "BUENA": (90, 100)})
    quotes = [CarrierQuote("BARATA", 12000, 1), CarrierQuote("BUENA", 18000, 2)]
    ranked = rank_quotes(dest(), quotes, s, cfg(), goods_cost=20000)
    assert names(ranked) == ["BUENA", "BARATA"]


def test_tie_window_goes_to_expected_value_then_cost():
    # p: A = (80+5.6)/108 = 0.7926, B = (78+5.6)/108 = 0.7741 (1.85 points apart: a tie)
    s = scores_of({"A": (80, 100), "B": (78, 100)})
    quotes = [CarrierQuote("A", 20000, 1), CarrierQuote("B", 15000, 2)]
    order = dest(total=89900)
    ev_a = (85.6 / 108) * (89900 - 20000 - 20000) - (1 - 85.6 / 108) * 20000
    ev_b = (83.6 / 108) * (89900 - 20000 - 15000) - (1 - 83.6 / 108) * 15000
    assert ev_b > ev_a
    ranked = rank_quotes(order, quotes, s, cfg(), goods_cost=20000)
    assert names(ranked) == ["B", "A"]
    assert ranked[0].expected_value == pytest.approx(ev_b)
    # outside the window (tie = 1 point) the higher p wins
    assert names(rank_quotes(order, quotes, s, cfg(carrier_p_tie=1.0), 20000)) == ["A", "B"]


def test_tie_with_equal_value_goes_to_the_cheaper():
    s = scores_of({"A": (80, 100), "B": (80, 100)})
    ranked = rank_quotes(dest(total=100000), [CarrierQuote("A", 18000, 1),
                                             CarrierQuote("B", 12000, 2)], s, cfg(), 0)
    assert names(ranked) == ["B", "A"]


def test_policy_ganancia_takes_the_best_expected_value():
    s = scores_of({"BARATA": (60, 100), "BUENA": (90, 100)})
    quotes = [CarrierQuote("BARATA", 8000, 1), CarrierQuote("BUENA", 45000, 2)]
    order = dest(total=120000)
    ranked = rank_quotes(order, quotes, s, cfg(carrier_policy="ganancia"), goods_cost=20000)
    assert ranked[0].expected_value == max(r.expected_value for r in ranked)
    assert names(ranked) == ["BARATA", "BUENA"]  # BUENA's freight eats its better odds
    assert names(rank_quotes(order, quotes, s, cfg(), 20000)) == ["BUENA", "BARATA"]


def test_policy_barata_is_the_cheapest_whatever_the_history():
    s = scores_of({"BARATA": (10, 100), "BUENA": (99, 100)})
    quotes = [CarrierQuote("BUENA", 18000, 2), CarrierQuote("BARATA", 12000, 1)]
    assert names(rank_quotes(dest(), quotes, s, cfg(carrier_policy="barata"), 0)) == [
        "BARATA", "BUENA"]
    assert names(rank_quotes(dest(), quotes, s, cfg(carrier_policy="rara"), 0))[0] == "BUENA"


def test_never_picks_negative_value_when_a_positive_one_exists():
    # total 30000, product 10000: BUENA (p 0.93) at 25000 loses money, OK (p 0.61) at 10000 earns
    s = scores_of({"BUENA": (95, 100), "OK": (60, 100)})
    quotes = [CarrierQuote("BUENA", 25000, 1), CarrierQuote("OK", 10000, 2)]
    ranked = rank_quotes(dest(total=30000), quotes, s, cfg(), goods_cost=10000)
    assert ranked[0].carrier == "OK" and ranked[0].expected_value > 0
    assert ranked[1].carrier == "BUENA" and ranked[1].expected_value < 0
    ev = ranked[1].expected_value
    assert ev == pytest.approx(ranked[1].p * (30000 - 10000 - 25000) - (1 - ranked[1].p) * 25000)


def test_all_negative_still_picks_the_best_delivery():
    s = scores_of({"A": (95, 100), "B": (60, 100)})
    quotes = [CarrierQuote("A", 28000, 1), CarrierQuote("B", 26000, 2)]
    ranked = rank_quotes(dest(total=30000), quotes, s, cfg(), goods_cost=10000)
    assert all(r.expected_value < 0 for r in ranked) and names(ranked) == ["A", "B"]


def test_unknown_carrier_gets_the_prior():
    s = scores_of({"FUERTE": (90, 100), "DEBIL": (40, 100)})
    quotes = [CarrierQuote("Nueva Transp", 15000, 1), CarrierQuote("FUERTE", 15000, 2),
              CarrierQuote("DEBIL", 15000, 3)]
    ranked = rank_quotes(dest(), quotes, s, cfg(), goods_cost=20000)
    assert names(ranked) == ["FUERTE", "Nueva Transp", "DEBIL"]
    new = ranked[1]
    assert (new.p, new.level, new.sample) == (PRIOR, "previo", 0)


def test_quote_names_are_normalized_before_the_lookup():
    s = scores_of({"INTERRAPIDISIMO": (90, 100), "ENVIA": (50, 100)})
    quotes = [CarrierQuote("Envía", 12000, 1), CarrierQuote("Interrapidísimo", 14000, 2)]
    ranked = rank_quotes(dest(), quotes, s, cfg(), goods_cost=20000)
    assert ranked[0].carrier == "Interrapidísimo" and ranked[0].level == "nacional"


def test_rank_quotes_is_pure():
    s = scores_of({"A": (80, 100), "B": (79, 100)})
    quotes = [CarrierQuote("A", 20000, 1), CarrierQuote("B", 15000, 2)]
    first = rank_quotes(dest(), quotes, s, cfg(), 20000)
    second = rank_quotes(dest(), quotes, s, cfg(), 20000)
    assert [(r.carrier, r.p, r.expected_value) for r in first] == [
        (r.carrier, r.p, r.expected_value) for r in second]
    assert [q.carrier for q in quotes] == ["A", "B"] and s.national["A"] == Tally(80, 100)


def test_local_level_data_changes_the_winner():
    s = scores_of({"ENVIA": (90, 100), "INTER": (80, 100)},
                  city={("ENVIA", "IBAGUE"): (2, 10), ("INTER", "IBAGUE"): (9, 10)})
    quotes = [CarrierQuote("ENVIA", 15000, 1), CarrierQuote("INTER", 15000, 2)]
    ranked = rank_quotes(dest(), quotes, s, cfg(), 20000)
    assert names(ranked) == ["INTER", "ENVIA"] and ranked[0].level == "ciudad"


# --- pick_carrier: legacy behavior, office rules, reasons -------------------------------------


QUOTES = [
    CarrierQuote("COORDINADORA", 21730, 5),
    CarrierQuote("INTERRAPIDISIMO", 23470, 3),
    CarrierQuote("ENVIA", 41027, 2),
]


def test_without_scores_it_is_the_cheapest():
    pick = pick_carrier(dest(), QUOTES)
    assert pick.chosen.carrier == "COORDINADORA" and pick.ranked == [] and pick.choice is None
    assert pick_carrier(dest(), QUOTES, None, cfg()).choice is None
    assert pick_carrier(dest(), QUOTES, scores_of(), None).choice is None


def test_with_scores_it_uses_the_policy_and_explains():
    s = scores_of({"COORDINADORA": (60, 100), "INTERRAPIDISIMO": (90, 100)},
                  department={("INTERRAPIDISIMO", "TOLIMA"): (18, 20)})
    pick = pick_carrier(dest(), QUOTES, s, cfg(), goods_cost=20000)
    assert pick.chosen.carrier == "INTERRAPIDISIMO" and pick.cheapest.carrier == "COORDINADORA"
    choice = pick.choice
    assert choice["policy"] == "entrega" and choice["chosen"] == "INTERRAPIDISIMO"
    assert choice["cheapest"] == "COORDINADORA"
    assert choice["reason"].startswith("Inter: ")
    assert "de entrega en Tolima (n=20)" in choice["reason"]
    # the rival is the best of the others: Envía has no history, so it stands at the 70 % prior
    assert "vs Envía 70 %" in choice["reason"] and "cuesta $17.557 menos" in choice["reason"]
    assert [q["carrier"] for q in choice["quotes"]][0] == "INTERRAPIDISIMO"
    flags = {q["carrier"]: q["chosen"] for q in choice["quotes"]}
    assert flags == {"INTERRAPIDISIMO": True, "COORDINADORA": False, "ENVIA": False}
    first = choice["quotes"][0]
    assert set(first) == {"carrier", "cost", "p", "level", "sample", "expected_value", "chosen",
                          "reason"}
    assert first["level"] == "departamento" and isinstance(first["cost"], int)
    assert pick.chosen_p == pytest.approx(first["p"] / 100, abs=0.001)


def test_office_pickup_named_carrier_comes_first():
    s = scores_of({"COORDINADORA": (99, 100), "INTERRAPIDISIMO": (30, 100)})
    order = dest(address1="Reclama en oficina Interrapidísimo Andes")
    pick = pick_carrier(order, QUOTES, s, cfg(), 20000)
    assert pick.chosen.carrier == "INTERRAPIDISIMO" and pick.office
    assert "la que nombra la dirección" in pick.choice["reason"]


def test_office_pickup_without_a_carrier_ranks_only_direct_quotes():
    quotes = [
        CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO"),
        CarrierQuote("COORDINADORA", 21730, 5),
        CarrierQuote("INTERRAPIDISIMO", 23470, 3),
        CarrierQuote("TCC", 18000, 10, trajectory="OTRAS POBLACIONES"),
    ]
    s = scores_of({"ENVIA": (99, 100), "TCC": (99, 100), "COORDINADORA": (60, 100),
                   "INTERRAPIDISIMO": (90, 100)})
    pick = pick_carrier(dest(address1="Recoger en oficina del pueblo"), quotes, s, cfg(), 20000)
    assert pick.chosen.carrier == "INTERRAPIDISIMO" and pick.office
    assert "sede propia" in pick.note and "mejor entrega" in pick.note
    barata = pick_carrier(dest(address1="Recoger en oficina del pueblo"), quotes, s,
                          cfg(carrier_policy="barata"), 20000)
    assert barata.chosen.carrier == "COORDINADORA" and "la más barata" in barata.note


def test_office_pickup_where_no_carrier_has_a_branch_still_waits():
    quotes = [CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO")]
    pick = pick_carrier(dest(address1="Recoger en oficina del pueblo"), quotes,
                        scores_of({"ENVIA": (9, 10)}), cfg(), 0)
    assert pick.chosen is None and pick.reason.startswith("recogida en oficina sin transportadora")


def test_single_quote_reason_and_barata_reason():
    pick = pick_carrier(dest(), [CarrierQuote("ENVIA", 15000, 2)], scores_of({"ENVIA": (9, 10)}),
                        cfg(), 0)
    assert pick.choice["reason"] == "Envía: única transportadora cotizada"
    barata = pick_carrier(dest(), QUOTES, scores_of({"ENVIA": (9, 10)}),
                          cfg(carrier_policy="barata"), 0)
    assert barata.chosen.carrier == "COORDINADORA" and "la más barata ($21.730)" in (
        barata.choice["reason"])


def test_no_history_for_anybody_says_so():
    pick = pick_carrier(dest(), QUOTES, scores_of({"OTRA": (9, 10)}), cfg(), 20000)
    assert "sin historial" in pick.choice["reason"] or "vs" in pick.choice["reason"]
    assert pick.chosen_p is None or pick.chosen_p != PRIOR


# --- assess / choose_carrier use the scores ---------------------------------------------------


@pytest.fixture
def history(monkeypatch):
    s = scores_of({"ENVIA": (60, 100), "COORDINADORA": (90, 100)})

    async def fake(settings_=None):
        return s

    monkeypatch.setattr(carriers, "cached_scores", fake)
    return s


async def test_assess_chooses_by_delivery_and_records_the_choice(session_factory, history):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi([CarrierQuote("ENVIA", 15000, 1), CarrierQuote("COORDINADORA", 18000, 4)])
    verdict = await assess(order, dropi, settings())
    assert verdict.ok and verdict.data["carrier"] == "COORDINADORA"
    [event] = [e for e in order.events if e.type == "carrier_choice"]
    assert event.source == "risk" and event.data["chosen"] == "COORDINADORA"
    assert event.data["cheapest"] == "ENVIA" and "Coordinadora" in event.data["reason"]
    # the same choice again is not recorded twice
    await assess(order, dropi, settings())
    assert len([e for e in order.events if e.type == "carrier_choice"]) == 1


async def test_profit_uses_the_carrier_p_only_without_a_buyer_profile(session_factory, history):
    quotes = [CarrierQuote("COORDINADORA", 18000, 4)]
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, FakeDropi(quotes), settings())
    profit = verdict.data["profit"]
    assert profit["p_source"] == "transportadora" and profit["profile_known"] is False
    assert profit["p_delivered"] == round(95.6 / 108 * 100)  # 89, not the flat 70
    known = FakeDropi(quotes, fingerprint=Fingerprint(80, 20, "Segura"))
    verdict = await assess(await load(session_factory, order.id), known, settings())
    assert verdict.data["profit"]["profile_known"] is True
    assert verdict.data["profit"]["p_delivered"] == 80
    assert "p_source" not in verdict.data["profit"]


async def test_assess_without_history_is_unchanged(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi([CarrierQuote("ENVIA", 40000, 1), CarrierQuote("COORD", 21730, 4)])
    verdict = await assess(order, dropi, settings())
    assert verdict.data["carrier"] == "COORD" and verdict.data["profit"]["p_delivered"] == 70
    assert not [e for e in order.events if e.type == "carrier_choice"]


async def test_choose_carrier_records_the_choice_with_dispatch_source(session_factory, history):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi([CarrierQuote("ENVIA", 15000, 1), CarrierQuote("COORDINADORA", 18000, 4)])
    quote, reason = await choose_carrier(order, dropi, settings())
    assert quote.carrier == "COORDINADORA" and reason == ""
    [event] = [e for e in order.events if e.type == "carrier_choice"]
    assert event.source == "dispatch"
    [trace] = [e for e in order.events if e.type == "tool_call"]
    assert trace.data["summary"].startswith("COORDINADORA $18.000 (Coordinadora: ")


async def test_cached_scores_reads_the_table_and_caches(session_factory, monkeypatch):
    import app.db as db

    monkeypatch.setattr(db, "SessionLocal", session_factory)
    carriers.reset_cache()
    assert await carriers.cached_scores() is None  # empty table: no history
    carriers.reset_cache()
    async with session_factory() as s:
        for i in range(3):
            s.add(CarrierOutcome(
                dropi_order_id=f"d{i}", carrier="ENVIA", city="CALI", department="VALLE",
                status_bucket="delivered", created_at=datetime.now(UTC) - timedelta(days=5)))
        await s.commit()
    got = await carriers.cached_scores()
    assert got.national["ENVIA"] == Tally(3, 3)
    async with session_factory() as s:
        await s.execute(CarrierOutcome.__table__.delete())
        await s.commit()
    assert (await carriers.cached_scores()).national["ENVIA"] == Tally(3, 3)  # cached


async def test_cached_scores_survives_a_broken_database(monkeypatch):
    import app.db as db

    class Broken:
        def __call__(self):
            raise RuntimeError("down")

    monkeypatch.setattr(db, "SessionLocal", Broken())
    carriers.reset_cache()
    assert await carriers.cached_scores() is None


# --- metrics ----------------------------------------------------------------------------------


def day(n: int) -> datetime:
    return datetime(2026, 11, 1, tzinfo=UTC) + timedelta(days=n)


def test_carrier_metrics():
    rows = [
        Outcome("ENVIA", "CALI", "VALLE", "delivered", day(0), day(2), freight=10000),
        Outcome("ENVIA", "CALI", "VALLE", "delivered", day(0), day(4), True, True, 14000),
        Outcome("ENVIA", "CALI", "VALLE", "delivered", day(1), None, freight=12000),
        Outcome("ENVIA", "CALI", "VALLE", "returned", day(1), day(6), True, False, 12000),
        Outcome("ENVIA", "CALI", "VALLE", "returned", day(1), day(6), False, False, None),
        Outcome("ENVIA", "CALI", "VALLE", "in_flight", day(2), None, True, False, 16000),
        Outcome("ENVIA", "CALI", "VALLE", "cancelled", day(2), None, True, True, 99999),
    ]
    m = carrier_metrics(rows)
    assert (m["shipped"], m["delivered"], m["returned"], m["in_flight"]) == (6, 3, 2, 1)
    assert m["sample"] == 5 and m["confidence"] == "baja"
    assert m["effectiveness"] == 60.0 and m["return_rate"] == 40.0
    assert m["novelty_rate"] == 50.0  # 3 of 6 shipped (the cancelled one does not count)
    assert m["novelty_recovery"] == 50.0  # 1 delivered of 2 closed with novelty
    assert m["office_rate"] == round(1 / 6 * 100, 1)
    assert m["avg_days_to_deliver"] == 3.0  # (2 + 4) / 2; the one without closed_at is unknown
    assert m["avg_freight"] == round((10000 + 14000 + 12000 + 12000 + 16000) / 5)
    assert m["cost_per_delivery"] == round((10000 + 14000 + 12000 + 12000 + 16000) / 3)


def test_metrics_unknowns_are_null_not_zero():
    m = carrier_metrics([Outcome("TCC", "CALI", None, "in_flight", day(0))])
    assert m["effectiveness"] is None and m["return_rate"] is None
    assert m["avg_days_to_deliver"] is None and m["avg_freight"] is None
    assert m["cost_per_delivery"] is None and m["novelty_recovery"] is None
    assert m["shipped"] == 1 and m["sample"] == 0


@pytest.mark.parametrize(("closed", "label"), [(0, "baja"), (9, "baja"), (10, "media"),
                                               (29, "media"), (30, "alta"), (500, "alta")])
def test_confidence_labels(closed, label):
    assert carriers.confidence(closed) == label


def test_report_ranking_departments_and_verdicts():
    rows = []
    for i in range(40):  # ENVIA: 36/40 delivered, Tolima
        rows.append(Outcome("ENVIA", "IBAGUE", "TOLIMA", "delivered" if i < 36 else "returned",
                            day(i)))
    for i in range(40):  # INTER: 26/40, a third with novelty
        rows.append(Outcome("INTERRAPIDISIMO", "IBAGUE", "TOLIMA",
                            "delivered" if i < 26 else "returned", day(i), had_novelty=i % 3 == 0))
    rows.append(Outcome("VELOCES", "HONDA", "TOLIMA", "delivered", day(0)))
    report = carriers.compute_scores_report(rows, cfg())
    assert [r["carrier"] for r in report["ranking"]] == ["ENVIA", "VELOCES", "INTERRAPIDISIMO"]
    envia = report["ranking"][0]
    assert envia["p"] == envia["score"] == round((36 + 5.6) / 48 * 100, 1)
    assert envia["verdict"] == "La que más entrega en tu tienda"
    # one perfect order (p 0.733) outranks 26/40 (0.658) but is flagged as too small to judge
    assert report["ranking"][2]["verdict"] == "Muchas novedades: úsala solo si es la única"
    assert report["ranking"][1]["verdict"].startswith("Pocos envíos")
    [tolima] = report["by_department"]
    assert tolima["department"] == "Tolima" and tolima["best"] == "ENVIA"
    assert [c["carrier"] for c in tolima["carriers"]] == ["ENVIA", "VELOCES", "INTERRAPIDISIMO"]
    assert tolima["carriers"][0]["sample"] == 40 and tolima["carriers"][0]["returned"] == 4


# --- the sync ---------------------------------------------------------------------------------

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


class HistoryDropi(NullDropi):
    configured = True

    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error
        self.windows: list[tuple[date, date]] = []

    async def order_history(self, since, until):
        self.windows.append((since, until))
        if self.error:
            raise self.error
        return self.rows


def row(order_id, status, carrier="ENVIA", city="Ibagué", created="2026-12-01 10:00:00", **kw):
    return {"order_id": order_id, "status": status, "shipping_company": carrier, "city": city,
            "created_at": created, **kw}


async def outcomes(session_factory) -> dict[str, CarrierOutcome]:
    async with session_factory() as s:
        return {o.dropi_order_id: o for o in (await s.execute(select(CarrierOutcome))).scalars()}


async def test_sync_upserts_buckets_names_and_is_idempotent(session_factory):
    rows = [
        row("1", "ENTREGADO", "Envía"),
        row("2", "DEVOLUCION", "INTER RAPIDISIMO"),
        row("3", "EN TRANSITO"),
        row("4", "CANCELADO"),
        row("5", "FACTURADO"),
        row("6", "NOVEDAD"),
        row("7", "PARA RECLAMAR EN OFICINA"),
        row("8", "ENTREGADO", ""),  # no carrier yet: not an outcome
        row("1", "ENTREGADO", "Envía"),  # repeated in the listing
    ]
    dropi = HistoryDropi(rows)
    async with session_factory() as s:
        assert await carriers.sync_history(s, dropi, cfg(), NOW) == 7
    first = await outcomes(session_factory)
    assert set(first) == {"1", "2", "3", "4", "5", "6", "7"}
    assert first["1"].carrier == "ENVIA" and first["2"].carrier == "INTERRAPIDISIMO"
    assert {k: v.status_bucket for k, v in first.items()} == {
        "1": "delivered", "2": "returned", "3": "in_flight", "4": "cancelled", "5": "other",
        "6": "in_flight", "7": "in_flight"}
    assert first["6"].had_novelty and first["7"].went_to_office and not first["3"].had_novelty
    assert first["1"].city == "IBAGUE" and first["1"].department is None
    async with session_factory() as s:
        await carriers.sync_history(s, dropi, cfg(), NOW + timedelta(hours=1))
        assert (await s.execute(select(func.count()).select_from(CarrierOutcome))).scalar() == 7
        marker = await s.get(Setting, carriers.SYNCED_KEY)
        assert marker.value["at"] == (NOW + timedelta(hours=1)).isoformat()


async def test_sync_windows_backfill_then_daily(session_factory):
    dropi = HistoryDropi([row("1", "EN TRANSITO")])
    async with session_factory() as s:
        await carriers.sync_history(s, dropi, cfg(), NOW)
        await carriers.sync_history(s, dropi, cfg(), NOW)
    today = date(2026, 12, 11)
    assert dropi.windows[0] == (today - timedelta(days=180), today + timedelta(days=1))
    assert dropi.windows[1] == (today - timedelta(days=30), today + timedelta(days=1))


async def test_sync_error_writes_nothing(session_factory):
    dropi = HistoryDropi(error=DropiUnavailable("caído"))
    async with session_factory() as s:
        with pytest.raises(DropiUnavailable):
            await carriers.sync_history(s, dropi, cfg(), NOW)
    assert await outcomes(session_factory) == {}


async def test_sync_closing_dates_and_sticky_flags(session_factory):
    async with session_factory() as s:
        await carriers.sync_history(s, HistoryDropi([row("1", "NOVEDAD"), row("2", "ENTREGADO")]),
                                    cfg(), NOW)
    seen = await outcomes(session_factory)
    assert seen["2"].closed_at is None  # first seen already closed: unknown
    later = NOW + timedelta(days=1)
    async with session_factory() as s:
        await carriers.sync_history(
            s, HistoryDropi([row("1", "ENTREGADO"), row("2", "ENTREGADO")]), cfg(), later)
    seen = await outcomes(session_factory)
    assert seen["1"].status_bucket == "delivered" and seen["1"].closed_at is not None
    assert seen["1"].closed_at.replace(tzinfo=UTC) == later  # we saw it open, then closed
    assert seen["1"].had_novelty is True  # NOVEDAD was seen once: it stays


async def test_sync_links_tuyos_orders_for_department_novelty_office_and_freight(session_factory):
    from app.services.orders import add_event, set_status

    async with session_factory() as s:
        order = Order(
            shopify_id=77, shopify_name="#77", status=OrderStatus.IN_TRANSIT, department="Tolima",
            city="Ibagué", dropi_order_id="500", carrier="Envía", total=Decimal("89900"),
            address1="x", raw={}, events=[],
        )
        add_event(order, "risk_assessed", "risk", {"ok": True, "freight": 15200})
        set_status(order, OrderStatus.INCIDENT, "novedad")
        set_status(order, OrderStatus.AT_OFFICE, "oficina")
        set_status(order, OrderStatus.DELIVERED, "entregado")
        order.status = OrderStatus.DELIVERED
        s.add(order)
        await s.commit()
    async with session_factory() as s:
        await carriers.sync_history(s, HistoryDropi([
            row("500", "ENTREGADO", "ENVIA", "Ibagué"),
            row("501", "ENTREGADO", "ENVIA", "ibague"),  # same city: learns the department
        ]), cfg(), NOW)
    seen = await outcomes(session_factory)
    linked = seen["500"]
    assert linked.department == "TOLIMA" and linked.had_novelty and linked.went_to_office
    assert linked.freight == 15200 and linked.source == "tuyos"
    assert linked.closed_at is not None
    assert seen["501"].department == "TOLIMA" and seen["501"].source == "dropi"
    assert seen["501"].had_novelty is False and seen["501"].freight is None


async def test_sync_adds_our_own_shipped_orders_dropi_did_not_list(session_factory):
    async with session_factory() as s:
        s.add(Order(shopify_id=1, shopify_name="#1", status=OrderStatus.DELIVERED, city="Cali",
                    department="Valle", dropi_order_id="900", carrier="Interrapidísimo",
                    address1="x", raw={}, events=[]))
        s.add(Order(shopify_id=2, shopify_name="#2", status=OrderStatus.CONFIRMED, city="Cali",
                    department="Valle", dropi_order_id="901", carrier="ENVIA", address1="x",
                    raw={}, events=[]))
        s.add(Order(shopify_id=3, shopify_name="#3", status=OrderStatus.DELIVERED, city="Cali",
                    department="Valle", dropi_order_id="902", carrier="ENVIA", is_test=True,
                    address1="x", raw={}, events=[]))
        await s.commit()
    async with session_factory() as s:
        await carriers.sync_history(s, HistoryDropi([]), cfg(), datetime.now(UTC))
    seen = await outcomes(session_factory)
    assert set(seen) == {"900"}  # not shipped yet / test orders are not outcomes
    assert seen["900"].carrier == "INTERRAPIDISIMO" and seen["900"].source == "tuyos"
    assert seen["900"].department == "VALLE" and seen["900"].status_bucket == "delivered"


# --- McpDropi.order_history: windows and pagination -------------------------------------------


class PagedSession:
    configured = True

    def __init__(self, total_rows=250, fail=False):
        self.calls: list[dict] = []
        self.total = total_rows
        self.fail = fail

    async def call_tool(self, name, arguments):
        assert name == "list_orders"
        self.calls.append(dict(arguments))
        if self.fail:
            return McpToolResult(tool=name, text="Error: boom", is_error=True)
        if arguments["from"] > "2026-06-01":  # one window has rows; the others are empty
            return McpToolResult(tool=name, text="", data={"items": []})
        first = arguments["start"]
        n = max(min(arguments["result_number"], self.total - first), 0)
        items = [row(str(first + i), "ENTREGADO") for i in range(n)]
        return McpToolResult(tool=name, text="", data={"items": items})


async def test_order_history_paginates_by_start_and_keeps_windows_under_90_days():
    session = PagedSession()
    dropi = McpDropi(session, cfg())
    rows = await dropi.order_history(date(2026, 3, 1), date(2026, 12, 11))
    assert len(rows) == 250  # 100 + 100 + 50, deduplicated
    first_window = [c for c in session.calls if c["from"] == "2026-03-01"]
    assert [c["start"] for c in first_window] == [0, 100, 200]
    assert all(c["result_number"] == 100 for c in session.calls)
    for c in session.calls:
        span = date.fromisoformat(c["until"]) - date.fromisoformat(c["from"])
        assert span.days <= 90
    assert session.calls[0]["from"] == "2026-03-01" and session.calls[-1]["until"] == "2026-12-11"
    froms = sorted({c["from"] for c in session.calls})
    assert len(froms) >= 3  # 285 days = four windows


async def test_order_history_tool_error_is_not_empty():
    from app.services.dropi_errors import DropiRejected

    with pytest.raises(DropiRejected):
        await McpDropi(PagedSession(fail=True), cfg()).order_history(
            date(2026, 12, 1), date(2026, 12, 11))


# --- worker -----------------------------------------------------------------------------------


def test_worker_registers_the_job_daily_at_0910_bogota():
    assert worker.sync_carrier_history in worker.WorkerSettings.functions
    job = next(c for c in worker.WorkerSettings.cron_jobs if c.name == "sync_carrier_history")
    assert job.hour == 9 and job.minute == 10


async def test_job_syncs_and_clears_the_cache(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_dropi", lambda: HistoryDropi([row("1", "ENTREGADO")]))
    assert await worker.sync_carrier_history({}) == "ok"
    assert set(await outcomes(session_factory)) == {"1"}


async def test_job_never_crashes_on_a_dropi_error(session_factory, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_dropi",
                        lambda: HistoryDropi(error=DropiUnavailable("caído")))
    assert await worker.sync_carrier_history({}) == "error"
    monkeypatch.setattr(worker, "get_dropi", lambda: HistoryDropi(error=RuntimeError("raro")))
    assert await worker.sync_carrier_history({}) == "error"
    monkeypatch.setattr(worker, "get_dropi", lambda: NullDropi())
    assert await worker.sync_carrier_history({}) == "not_configured"


# --- API --------------------------------------------------------------------------------------


async def put_history(session_factory):
    async with session_factory() as s:
        for i in range(12):
            s.add(CarrierOutcome(
                dropi_order_id=f"a{i}", carrier="ENVIA", city="IBAGUE", department="TOLIMA",
                status_bucket="delivered" if i < 10 else "returned",
                created_at=datetime.now(UTC) - timedelta(days=3 + i)))
            s.add(CarrierOutcome(
                dropi_order_id=f"b{i}", carrier="INTERRAPIDISIMO", city="IBAGUE",
                department="TOLIMA", status_bucket="delivered" if i < 6 else "returned",
                created_at=datetime.now(UTC) - timedelta(days=3 + i)))
        await s.commit()


async def test_report_endpoint_shape(client, auth, session_factory):
    assert (await client.get("/api/carriers")).status_code == 401
    empty = (await client.get("/api/carriers", headers=auth)).json()
    assert empty["ranking"] == [] and empty["by_department"] == [] and empty["synced_at"] is None
    assert empty["days"] == 180 and empty["policy"] == "entrega" and empty["prior"] == 70.0
    assert any("Aún no hay historial" in n for n in empty["notes"])
    await put_history(session_factory)
    async with session_factory() as s:
        s.add(Setting(key=carriers.SYNCED_KEY, value={"at": "2026-12-11T09:10:20+00:00"}))
        await s.commit()
    data = (await client.get("/api/carriers?days=90", headers=auth)).json()
    assert data["days"] == 90 and data["synced_at"] == "2026-12-11T09:10:20+00:00"
    [top, second] = data["ranking"]
    assert top["carrier"] == "ENVIA" and second["carrier"] == "INTERRAPIDISIMO"
    assert set(top) == {
        "carrier", "score", "p", "confidence", "sample", "shipped", "delivered", "returned",
        "in_flight", "effectiveness", "return_rate", "novelty_rate", "novelty_recovery",
        "office_rate", "avg_days_to_deliver", "avg_freight", "cost_per_delivery", "verdict"}
    assert top["confidence"] == "media" and top["effectiveness"] == 83.3
    assert top["p"] == round((10 + 5.6) / 20 * 100, 1)
    [dept] = data["by_department"]
    assert dept["department"] == "Tolima" and dept["best"] == "ENVIA"
    assert set(dept["carriers"][0]) == {"carrier", "p", "sample", "delivered", "returned",
                                        "confidence"}
    assert (await client.get("/api/carriers?days=1", headers=auth)).status_code == 422


async def test_sync_endpoint_enqueues_the_job(client, auth, queue):
    assert (await client.post("/api/carriers/sync")).status_code == 401
    response = await client.post("/api/carriers/sync", headers=auth)
    assert response.json() == {"queued": True}
    assert queue.jobs[0][0] == "sync_carrier_history"
    assert queue.jobs[0][2].startswith("carrier_sync:manual:")


async def test_suggest_ranks_quotes_with_history(client, auth, session_factory, monkeypatch):
    await put_history(session_factory)
    seen = {}

    class Dropi(FakeDropi):
        async def quote_shipping(self, city, department, products):
            seen.update(city=city, department=department, products=products)
            return [CarrierQuote("INTERRAPIDISIMO", 14000, 3), CarrierQuote("Envía", 17000, 2)]

    monkeypatch.setattr("app.api.carriers.get_dropi", lambda: Dropi())
    response = await client.get(
        "/api/carriers/suggest?city=Ibagué&department=Tolima&total=89900&products=candela:2",
        headers=auth)
    assert response.status_code == 200
    data = response.json()
    assert data["policy"] == "entrega" and data["chosen"] == "Envía"
    assert [q["carrier"] for q in data["quotes"]] == ["Envía", "INTERRAPIDISIMO"]
    best = data["quotes"][0]
    assert best["chosen"] is True and best["level"] == "ciudad" and best["sample"] == 12
    assert "de entrega en Ibagué (n=12)" in best["reason"] and "vs Inter" in data["reason"]
    assert data["reason"] == best["reason"]
    assert seen["products"][0]["id"] == 2106565 and seen["products"][0]["quantity"] == 2
    assert sum(p["price"] * p["quantity"] for p in seen["products"]) == pytest.approx(89900, abs=2)


async def test_suggest_without_history_still_ranks_by_value(client, auth, monkeypatch):
    class Dropi(FakeDropi):
        async def quote_shipping(self, city, department, products):
            return [CarrierQuote("ENVIA", 17000, 2), CarrierQuote("TCC", 15000, 1)]

    monkeypatch.setattr("app.api.carriers.get_dropi", lambda: Dropi())
    data = (await client.get("/api/carriers/suggest?city=Cali&total=80000", headers=auth)).json()
    assert data["chosen"] == "TCC" and {q["level"] for q in data["quotes"]} == {"previo"}


@pytest.mark.parametrize(("query", "text"), [
    ("city=&total=1000", "ciudad"),
    ("city=Cali&total=0", "total"),
    ("city=Cali&total=1000&products=zzz", "Producto desconocido"),
    ("city=Cali&total=1000&products=candela:x", "Cantidad"),
])
async def test_suggest_bad_input_is_422(client, auth, query, text):
    response = await client.get(f"/api/carriers/suggest?{query}", headers=auth)
    assert response.status_code == 422 and text in response.json()["detail"]


async def test_suggest_dropi_down_or_missing_is_503(client, auth, monkeypatch):
    monkeypatch.setattr("app.api.carriers.get_dropi", lambda: NullDropi())
    response = await client.get("/api/carriers/suggest?city=Cali&total=1000", headers=auth)
    assert response.status_code == 503 and response.json()["detail"]
    monkeypatch.setattr("app.api.carriers.get_dropi",
                        lambda: FakeDropi(quote_error=DropiUnavailable("caído")))
    response = await client.get("/api/carriers/suggest?city=Cali&total=1000", headers=auth)
    assert response.status_code == 503 and "cotizar" in response.json()["detail"]


async def test_suggest_without_coverage(client, auth, monkeypatch):
    monkeypatch.setattr("app.api.carriers.get_dropi", lambda: FakeDropi([]))
    data = (await client.get("/api/carriers/suggest?city=Cali&total=1000", headers=auth)).json()
    assert data["chosen"] is None and data["quotes"] == [] and "cubre" in data["reason"]


async def test_order_detail_exposes_carrier_choice(client, auth, session_factory, history):
    order_id = await make_order(session_factory)
    plain = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    assert plain["carrier_choice"] is None
    async with session_factory() as s:
        order = (await s.execute(select(Order).where(Order.id == order_id)
                                 .options(selectinload(Order.events)))).scalar_one()
        dropi = FakeDropi([CarrierQuote("ENVIA", 15000, 1), CarrierQuote("COORDINADORA", 18000, 4)])
        await assess(order, dropi, settings())
        await s.commit()
    data = (await client.get(f"/api/orders/{order_id}", headers=auth)).json()
    choice = data["carrier_choice"]
    assert set(choice) == {"policy", "chosen", "cheapest", "reason", "quotes"}
    assert choice["chosen"] == "COORDINADORA" and choice["cheapest"] == "ENVIA"
    assert choice["quotes"][0]["chosen"] is True
    assert any(e["type"] == "carrier_choice" for e in data["events"])
    listing = (await client.get("/api/orders", headers=auth)).json()
    assert "carrier_choice" not in listing[0]


# --- agent tool and demo ----------------------------------------------------------------------


async def test_agent_tool_returns_the_report(session_factory, monkeypatch):
    from app import agent_mcp

    await put_history(session_factory)
    monkeypatch.setattr(agent_mcp, "SessionLocal", session_factory)
    data = await agent_mcp.ver_transportadoras()
    assert [r["carrier"] for r in data["ranking"]] == ["ENVIA", "INTERRAPIDISIMO"]


def test_demo_history_has_visible_differences():
    rows = history_records(NOW)
    by = {}
    for r in rows:
        key = (normalize_carrier(r["carrier"]), normalize_place(r["city"]))
        by.setdefault(key, []).append(r["status"])
    assert {k[0] for k in by} >= {"ENVIA", "INTERRAPIDISIMO", "TCC", "COORDINADORA", "VELOCES"}
    assert len({r["order_id"] for r in rows}) == len(rows)

    def rate(carrier, city):
        s = by[(carrier, normalize_place(city))]
        return s.count("ENTREGADO") / (s.count("ENTREGADO") + s.count("DEVOLUCION"))

    assert rate("ENVIA", "Bogotá") - rate("ENVIA", "Villavicencio") >= 0.3
    assert rate("INTERRAPIDISIMO", "Villavicencio") > rate("ENVIA", "Villavicencio")
    assert rate("COORDINADORA", "Barranquilla") > rate("TCC", "Barranquilla")
    assert set(HISTORY_CITIES) == {"Bogotá", "Medellín", "Cali", "Barranquilla", "Bucaramanga",
                                   "Villavicencio"}


async def test_demo_seed_produces_carrier_history_with_visible_differences(
    demo_env, session_factory, queue  # noqa: F811
):
    from app.services import demo_seed

    await demo_seed.seed(queue)
    seen = await outcomes(session_factory)
    assert len(seen) >= 250
    assert {o.carrier for o in seen.values()} >= {"ENVIA", "INTERRAPIDISIMO", "TCC", "COORDINADORA"}
    async with session_factory() as s:
        report = await carriers.compute_report(s, cfg())
    ranking = {r["carrier"]: r for r in report["ranking"]}
    assert len(ranking) >= 4 and report["synced_at"]
    assert max(r["p"] for r in ranking.values()) - min(r["p"] for r in ranking.values()) >= 5
    assert ranking["TCC"]["novelty_rate"] > ranking["ENVIA"]["novelty_rate"]
    best = {d["department"]: d["best"] for d in report["by_department"]}
    assert best["Meta"] == "INTERRAPIDISIMO" and best["Atlántico"] == "COORDINADORA"
    assert len(set(best.values())) >= 3  # the winner changes with the destination
    await demo_seed.seed(queue)  # idempotent
    assert len(await outcomes(session_factory)) == len(seen)
