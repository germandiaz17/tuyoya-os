"""Stock thermometer: drawdown, levels, own sales, variations, alerts, API, job and snapshots."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import Order, OrderStatus, Setting, StockSnapshot
from app.services import push, stock
from app.services.dropi import NullDropi, ProductStock
from app.services.dropi_mcp import McpDropi, McpToolResult, parse_toon

NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
SETTINGS = Settings(
    dropi_product_map='{"candela": 2106565, "polo": 2293984}',
    dropi_variable_keys="polo",
    demo_mode=False,
)


def at(days_ago: float) -> datetime:
    return NOW - timedelta(days=days_ago)


# --- pure helpers --------------------------------------------------------------------------


def test_drawdown_ignores_restocks():
    points = [(at(4), 1000), (at(3), 900), (at(2), 2000), (at(0), 1800)]
    # drops: 100 + 200 over 4 days; the rise of 1100 is a restock
    assert stock.drawdown_per_day(points) == pytest.approx(75.0)


def test_drawdown_needs_a_day_of_data():
    assert stock.drawdown_per_day([(at(0.5), 100), (at(0), 50)]) is None
    assert stock.drawdown_per_day([(at(0), 50)]) is None
    assert stock.drawdown_per_day([]) is None


def test_last_restock_needs_a_real_rise():
    points = [(at(5), 1000), (at(4), 1010), (at(3), 900), (at(2), 1500), (at(1), 1400)]
    assert stock.last_restock(points) == at(2)  # +10 on 1000 is under 2 %
    assert stock.last_restock([(at(2), 10), (at(1), 14)]) is None  # under 5 units
    assert stock.last_restock([(at(2), 100), (at(1), 90)]) is None


@pytest.mark.parametrize(
    ("units", "days", "level"),
    [
        (None, None, "unknown"),
        (0, 5.0, "out"),
        (19, 100.0, "critical"),  # under min_units, whatever the days
        (500, 2.9, "critical"),
        (500, 3.0, "risk"),
        (500, 6.9, "risk"),
        (500, 7.0, "watch"),
        (500, 13.9, "watch"),
        (500, 14.0, "ok"),
        (500, None, "ok"),
    ],
)
def test_level_thresholds(units, days, level):
    assert stock.level_for(units, days, SETTINGS) == level


def test_runs_out_on_uses_bogota_dates():
    late = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)  # still 9 Dec 22:00 in Bogotá
    assert stock.runs_out_on(late, 0.5, "critical") == "2026-12-10"
    assert stock.runs_out_on(late, 2.0, "critical") == "2026-12-11"
    assert stock.runs_out_on(late, None, "ok") is None
    assert stock.runs_out_on(late, None, "unknown") is None
    assert stock.runs_out_on(late, None, "out") == "2026-12-09"  # today, in Bogotá


# --- snapshots ----------------------------------------------------------------------------


class FakeDropi:
    configured = True

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer or {}, error, []

    async def product_stock(self, wanted):
        self.calls.append(wanted)
        if self.error:
            raise self.error
        return self.answer


POLO = ProductStock(
    2293984, "POLO PIQUE", 5049,
    {5001: (4999, "ROJO / M"), 5002: (50, "AZUL / L")},
)
CANDELA = ProductStock(2106565, "CANDELA 300 ML + REGALO", 90282)


async def rows(session_factory):
    async with session_factory() as s:
        return list((await s.execute(select(StockSnapshot))).scalars())


async def test_take_snapshot_writes_rows_and_prunes_old(session_factory):
    async with session_factory() as s:
        s.add(StockSnapshot(product_key="candela", dropi_product_id=2106565, stock=1,
                            taken_at=NOW - timedelta(days=61)))
        s.add(StockSnapshot(product_key="candela", dropi_product_id=2106565, stock=2,
                            taken_at=NOW - timedelta(days=59)))
        await s.commit()
    dropi = FakeDropi({2106565: CANDELA, 2293984: POLO})
    async with session_factory() as s:
        written = await stock.take_snapshot(s, dropi, SETTINGS, NOW)
    assert written == 4  # candela, polo total and its two variations
    assert dropi.calls == [{2106565: "candela", 2293984: "polo"}]
    saved = await rows(session_factory)
    assert sorted(r.stock for r in saved) == [2, 50, 4999, 5049, 90282]  # the 61-day row is gone
    variation = next(r for r in saved if r.variation_id == 5001)
    assert variation.label == "ROJO / M" and variation.product_key == "polo"


async def test_take_snapshot_failure_writes_nothing(session_factory):
    from app.services.dropi_errors import DropiRejected

    async with session_factory() as s:
        with pytest.raises(DropiRejected):
            await stock.take_snapshot(s, FakeDropi(error=DropiRejected("x")), SETTINGS, NOW)
    assert await rows(session_factory) == []


class FakeMcpSession:
    configured = True

    def __init__(self, text):
        self.text, self.calls = text, []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return McpToolResult(tool=name, text=self.text, data=parse_toon(self.text))


TOON = """items[2]:
  - id: 2106565
    name: CANDELA 300 ML + REGALO
    sale_price: 13500
    stock: 90282
    variations[0]:
  - id: 2293984
    name: POLO PIQUE
    sale_price: 28000
    stock: 0
    variations[2]:
      - id: 5001
        stock: 4999
        attributes[2]{name,value}:
          COLOR,ROJO
          TALLA,M
      - id: 5002
        stock: 50
        attributes[1]{name,value}:
          COLOR,AZUL
count: 2
"""


async def test_take_snapshot_reads_the_mcp_list_products_with_get_stock(session_factory):
    session = FakeMcpSession(TOON)
    async with session_factory() as s:
        written = await stock.take_snapshot(s, McpDropi(session), SETTINGS, NOW)
    assert written == 4
    assert session.calls
    assert {name for name, _ in session.calls} == {"list_products"}
    assert all(args["get_stock"] is True for _, args in session.calls)
    assert {args["search"] for _, args in session.calls} == {"candela", "polo"}
    saved = {(r.dropi_product_id, r.variation_id): r for r in await rows(session_factory)}
    assert saved[(2293984, None)].stock == 5049  # the product row says 0: sum of variations
    assert saved[(2293984, 5001)].label == "ROJO / M"
    assert saved[(2106565, None)].stock == 90282


async def test_mcp_product_stock_error_is_rejected():
    from app.services.dropi_errors import DropiRejected

    class Failing(FakeMcpSession):
        async def call_tool(self, name, arguments):
            return McpToolResult(tool=name, text="Error: boom", is_error=True)

    with pytest.raises(DropiRejected):
        await McpDropi(Failing("")).product_stock({1: "candela"})


async def test_null_dropi_has_no_stock():
    assert await NullDropi().product_stock({1: "x"}) == {}


# --- assessment ---------------------------------------------------------------------------


async def add_snaps(session_factory, pid, key, series, variation_id=None, label=""):
    """series: [(days_ago, stock)]"""
    async with session_factory() as s:
        for days, units in series:
            s.add(StockSnapshot(product_key=key, dropi_product_id=pid, variation_id=variation_id,
                                label=label, stock=units, taken_at=at(days)))
        await s.commit()


async def add_order(session_factory, n, items, status=OrderStatus.CONFIRMED, days_ago=1,
                    dropi_id=None, is_test=False):
    async with session_factory() as s:
        s.add(Order(
            shopify_id=n, shopify_name=f"#{n}", status=status, is_test=is_test,
            dropi_order_id=dropi_id, created_at=at(days_ago),
            raw={"line_items": [
                {"title": t, "quantity": q, "price": "1000", "sku": sku} for t, q, sku in items
            ]},
        ))
        await s.commit()


async def assessed(session_factory, settings=SETTINGS):
    async with session_factory() as s:
        return await stock.assess(s, settings, NOW)


def by_key(report):
    return {p["key"]: p for p in report["products"]}


async def test_assess_without_readings_is_unknown(session_factory):
    report = await assessed(session_factory)
    assert report["taken_at"] is None
    assert {p["level"] for p in report["products"]} == {"unknown"}
    assert {p["runs_out_on"] for p in report["products"]} == {None}
    assert report["thresholds"] == {
        "watch_days": 14, "risk_days": 7, "critical_days": 3, "min_units": 20
    }


async def test_market_speed_and_days_left(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(3, 1000), (2, 800), (0, 400)],
                    label="CANDELA 300 ML + REGALO")
    candela = by_key(await assessed(session_factory))["candela"]
    assert candela["stock"] == 400
    assert candela["market_per_day"] == 200.0
    assert candela["per_day"] == 200.0
    assert candela["days_left"] == 2.0
    assert candela["runs_out_on"] == "2026-12-11"  # 20:00 UTC = 15:00 Bogotá, + 2 days
    assert candela["level"] == "critical" and candela["level_label"] == "Crítico"
    assert candela["action"] == "Pausa la campaña ya"
    assert candela["name"] == "CANDELA 300 ML + REGALO"
    assert [h["stock"] for h in candela["history"]] == [1000, 800, 400]


async def test_own_sales_and_pending_units(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(0.2, 700)])  # no drawdown yet
    await add_order(session_factory, 1, [("Candela aromática", 14, "")],
                    status=OrderStatus.DELIVERED, days_ago=2, dropi_id="D1")
    await add_order(session_factory, 2, [("Candela aromática", 7, "")],
                    status=OrderStatus.CANCELLED, days_ago=2)  # cancelled: not sold
    await add_order(session_factory, 3, [("Candela aromática", 5, "")],
                    status=OrderStatus.CONFIRMED, days_ago=0.5)  # pending in Dropi
    await add_order(session_factory, 4, [("Candela aromática", 9, "")],
                    status=OrderStatus.AWAITING_CONFIRMATION, days_ago=1, is_test=True)
    await add_order(session_factory, 5, [("Candela aromática", 3, "")],
                    status=OrderStatus.DISPATCHED, days_ago=10, dropi_id="D2")  # outside window
    candela = by_key(await assessed(session_factory))["candela"]
    assert candela["market_per_day"] is None
    assert candela["runs_out_on"] is not None
    assert candela["own_per_day"] == 2.7  # (14 + 5) / 7 days
    assert candela["per_day"] == 2.7
    assert candela["pending_units"] == 5
    assert candela["days_left"] == round((700 - 5) / 2.7, 1)


async def test_unmapped_line_does_not_hide_the_rest(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(0.2, 700)])
    await add_order(session_factory, 1, [("Llavero misterioso", 4, ""), ("Candela", 7, "")],
                    status=OrderStatus.DELIVERED, dropi_id="D1")
    candela = by_key(await assessed(session_factory))["candela"]
    assert candela["own_per_day"] == 1.0


async def test_variable_product_total_and_weak_variation(session_factory):
    polo = 2293984
    await add_snaps(session_factory, polo, "polo", [(3, 5200), (0, 5049)], label="POLO PIQUE")
    await add_snaps(session_factory, polo, "polo", [(3, 5100), (0, 4999)], 5001, "ROJO / M")
    await add_snaps(session_factory, polo, "polo", [(3, 100), (0, 50)], 5002, "AZUL / L")
    await add_snaps(session_factory, polo, "polo", [(3, 9), (0, 9)], 5003, "NEGRO / S")  # unsold
    await add_order(session_factory, 1, [("Polo piqué", 3, "5001")],
                    status=OrderStatus.DELIVERED, dropi_id="D1")
    await add_order(session_factory, 2, [("Polo piqué", 35, "5002")],
                    status=OrderStatus.DELIVERED, dropi_id="D2", days_ago=2)
    product = by_key(await assessed(session_factory))["polo"]
    assert product["stock"] == 5049  # product-level row = sum of variations
    assert [v["id"] for v in product["variations"]] == [5001, 5002]  # only the ones we sold
    weak = next(v for v in product["variations"] if v["id"] == 5002)
    assert weak["label"] == "AZUL / L" and weak["stock"] == 50
    assert weak["per_day"] == 16.7 and weak["days_left"] == 3.0 and weak["level"] == "risk"
    assert product["variations"][0]["level"] == "ok"
    assert weak["runs_out_on"] == "2026-12-12"  # + 3 days
    assert product["variations"][0]["runs_out_on"] is not None
    assert product["level"] == "risk"  # the weak variation worsens the product


async def test_sorted_worst_first_and_restock(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(3, 90000), (0, 89000)])
    await add_snaps(session_factory, 2293984, "polo", [(3, 100), (2, 60), (1, 500), (0, 480)])
    report = await assessed(session_factory)
    levels = [p["level"] for p in report["products"]]
    assert levels == sorted(levels, key=lambda lv: stock.RANK[lv])
    polo = by_key(report)["polo"]
    assert polo["last_restock_at"] == at(1).isoformat()
    assert report["taken_at"] == at(0).isoformat()


# --- alerts -------------------------------------------------------------------------------


@pytest.fixture
def pushes(monkeypatch):
    sent: list[dict] = []

    async def fake(session, settings, payload):
        sent.append(payload)
        return 1

    monkeypatch.setattr(push, "send_push", fake)
    return sent


def report_with(level, units=180, days=2.0, key="candela"):
    return {"products": [{
        "key": key, "level": level, "level_label": stock.LABELS[level],
        "action": stock.ACTIONS[level], "stock": units, "days_left": days,
    }]}


async def notify(session_factory, report):
    async with session_factory() as s:
        return await stock.notify_changes(s, SETTINGS, report)


async def test_notify_once_on_worsening_and_once_on_recovery(session_factory, pushes):
    assert await notify(session_factory, report_with("ok", 5000, 90.0)) == []
    assert await notify(session_factory, report_with("risk", 180, 6.0)) == ["candela"]
    assert pushes[-1]["title"] == "Stock en riesgo: Candela"
    assert pushes[-1]["url"] == "/stock"
    assert "Quedan ~6 días (180 u.)" in pushes[-1]["body"]
    assert await notify(session_factory, report_with("risk", 170, 5.5)) == []  # same level
    assert await notify(session_factory, report_with("critical", 80, 2.0)) == ["candela"]
    assert pushes[-1]["title"] == "Stock crítico: Candela"
    assert pushes[-1]["body"] == "Quedan ~2 días (80 u.). Pausa la campaña ya."
    assert await notify(session_factory, report_with("critical", 70, 1.9)) == []
    assert await notify(session_factory, report_with("out", 0, None)) == ["candela"]
    assert pushes[-1]["title"] == "Stock agotado: Candela"
    assert await notify(session_factory, report_with("ok", 9000, 40.0)) == ["candela"]
    assert pushes[-1]["title"] == "Stock repuesto: Candela"
    assert await notify(session_factory, report_with("ok", 9000, 40.0)) == []
    assert len(pushes) == 4
    async with session_factory() as s:
        assert (await s.get(Setting, stock.LEVELS_KEY)).value == {"candela": "ok"}


async def test_no_push_between_good_levels_or_partial_recovery(session_factory, pushes):
    await notify(session_factory, report_with("watch", 400, 10.0))
    await notify(session_factory, report_with("ok", 9000, 40.0))
    await notify(session_factory, report_with("critical", 80, 2.0))
    await notify(session_factory, report_with("risk", 150, 5.0))  # better but still bad
    assert [p["title"] for p in pushes] == ["Stock crítico: Candela"]


# --- API, job -----------------------------------------------------------------------------


async def test_api_requires_auth(client):
    assert (await client.get("/api/stock")).status_code == 401
    assert (await client.post("/api/stock/refresh")).status_code == 401


async def test_api_returns_the_contract(client, auth, session_factory, monkeypatch):
    from app.config import get_settings
    from app.main import app

    app.dependency_overrides[get_settings] = lambda: SETTINGS
    now = datetime.now(UTC)
    async with session_factory() as s:
        for days, units in ((3, 1000), (0, 900)):
            s.add(StockSnapshot(product_key="candela", dropi_product_id=2106565, stock=units,
                                label="CANDELA", taken_at=now - timedelta(days=days)))
        await s.commit()
    body = (await client.get("/api/stock", headers=auth)).json()
    assert set(body) == {"taken_at", "products", "thresholds"}
    candela = next(p for p in body["products"] if p["key"] == "candela")
    assert set(candela) == {
        "key", "name", "dropi_product_id", "stock", "pending_units", "market_per_day",
        "own_per_day", "per_day", "days_left", "runs_out_on", "level", "level_label", "action",
        "last_restock_at", "history", "variations",
    }
    assert candela["stock"] == 900 and candela["level"] == "ok"
    levels = [p["level"] for p in body["products"]]
    assert levels == sorted(levels, key=lambda lv: stock.RANK[lv])


async def test_refresh_enqueues_one_job_per_minute(client, auth, queue):
    first = await client.post("/api/stock/refresh", headers=auth)
    second = await client.post("/api/stock/refresh", headers=auth)
    assert first.json() == {"queued": True} == second.json()
    names = {(f, jid) for f, _, jid in queue.jobs}
    assert len(names) <= 2 and all(f == "stock_snapshot" for f, _ in names)
    assert all(jid.startswith("stock_snapshot:manual:") for _, jid in names)


async def test_worker_job_snapshots_assesses_and_notifies(session_factory, pushes, monkeypatch):
    from app import worker

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: SETTINGS)
    dropi = FakeDropi({2106565: ProductStock(2106565, "CANDELA", 10)})  # under min_units
    monkeypatch.setattr(worker, "get_dropi", lambda: dropi)
    assert await worker.stock_snapshot({}) == "ok"
    assert [p["title"] for p in pushes] == ["Stock crítico: Candela"]
    assert len(await rows(session_factory)) == 1


async def test_worker_job_logs_dropi_errors_without_raising(session_factory, pushes, monkeypatch):
    from app import worker
    from app.services.dropi_errors import DropiUnavailable

    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(worker, "get_dropi", lambda: FakeDropi(error=DropiUnavailable("down")))
    assert await worker.stock_snapshot({}) == "error"
    assert pushes == [] and await rows(session_factory) == []


def test_job_and_cron_are_registered():
    from app import worker

    assert worker.stock_snapshot in worker.WorkerSettings.functions
    assert any(c.name == "stock_snapshot" for c in worker.WorkerSettings.cron_jobs)


async def test_out_of_stock_runs_out_today(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(3, 100), (0, 0)])
    candela = by_key(await assessed(session_factory))["candela"]
    assert candela["level"] == "out" and candela["runs_out_on"] == "2026-12-09"


async def test_demo_seed_shows_variety(session_factory, monkeypatch):
    from app.services import demo_seed

    monkeypatch.setattr(demo_seed, "_factory", lambda: session_factory)
    settings = Settings(demo_mode=True)
    assert await demo_seed.seed_stock(NOW) > 0
    assert await demo_seed.seed_stock(NOW) == 0  # idempotent
    async with session_factory() as s:
        report = await stock.assess(s, settings, NOW)
    levels = {p["key"]: p["level"] for p in report["products"]}
    assert levels["candela"] == "ok" and levels["bloom"] == "watch"
    assert levels["olla freidora"] == "critical"
    assert by_key(report)["polo"]["stock"] == 790
