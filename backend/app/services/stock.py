"""Stock thermometer: how many days of operation the supplier's Dropi stock still covers.

Why: in dropshipping the stock belongs to the supplier and is shared with every seller, so the
useful measure is days of coverage, not a percentage of what we started with. The owner must
pause the Meta campaign before a product runs out.
How: `take_snapshot` (every 3 h) stores the Dropi stock per product and variation;
`assess` turns the snapshots plus our own sales into days left, a level and an action;
`notify_changes` sends one push when a product gets worse (risk, critical, out) or recovers.
Invariants:
- Speed = max(market drawdown, own sales per day). The drawdown counts only drops between
  readings; rises are restocks and are ignored. Less than 24 h of readings gives no drawdown.
- `runs_out_on` is now + days left as a Bogotá (UTC-5) date; today when out; null without speed.
- Days left subtract the units of our orders that are not in Dropi yet (they will take stock).
- A VARIABLE product's level is the worst of its own and its recently sold variations'.
- Levels: out (no stock), critical (< STOCK_MIN_UNITS or < STOCK_CRITICAL_DAYS), risk, watch, ok;
  unknown when there is no reading.
- A push is sent only when the level changes, never twice for the same level.
On failure: a Dropi error propagates out of `take_snapshot` before anything is written.
Tests: tests/test_stock.py
"""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Order, OrderStatus, Setting, StockSnapshot
from app.services import push
from app.services.dropi import DropiClient
from app.services.risk import dropi_products

LEVELS_KEY = "stock_levels"
VARIATION_WINDOW_DAYS = 30
HISTORY_DAYS = 7
SNAPSHOT_EVERY = timedelta(hours=3)  # the stock_snapshot cron cycle
STALE_AFTER = 2 * SNAPSHOT_EVERY  # own latest reading older than this: Dropi stopped listing it
STALE_ACTION = "Dropi no lo listó en las últimas lecturas: verifica el stock directamente en Dropi"

# Worst first: also the order of the page.
RANK = {"out": 0, "critical": 1, "risk": 2, "watch": 3, "unknown": 4, "ok": 5}
LABELS = {
    "ok": "Sano",
    "watch": "Atento",
    "risk": "Riesgo",
    "critical": "Crítico",
    "out": "Agotado",
    "unknown": "Sin datos",
}
ACTIONS = {
    "ok": "Puedes escalar",
    "watch": "No subas presupuesto; pregunta al proveedor por reposición",
    "risk": "Baja presupuesto y busca proveedor de respaldo",
    "critical": "Pausa la campaña ya",
    "out": "Campaña pausada: los pedidos nuevos no se pueden despachar",
    "unknown": "Esperando la primera lectura de stock",
}
PUSH_TITLES = {"risk": "Stock en riesgo", "critical": "Stock crítico", "out": "Stock agotado"}
BAD = ("risk", "critical", "out")
GOOD = ("ok", "watch")
# Our orders that will still take units from Dropi (no Dropi order yet).
PENDING_STATUSES = (
    OrderStatus.RECEIVED,
    OrderStatus.VALIDATED,
    OrderStatus.NEEDS_INFO,
    OrderStatus.AWAITING_CONFIRMATION,
    OrderStatus.CONFIRMED,
)
NOT_SOLD = (OrderStatus.CANCELLED, OrderStatus.TEST)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


# --- pure helpers --------------------------------------------------------------------------


def drawdown_per_day(points: list[tuple[datetime, int]]) -> float | None:
    """Units the supplier's stock loses per day: the sum of the DROPS between consecutive
    readings over the span. Rises are restocks and are ignored. None under 24 h of data."""
    if len(points) < 2:
        return None
    span = (_aware(points[-1][0]) - _aware(points[0][0])).total_seconds() / 86400
    if span < 1:
        return None
    dropped = sum(max(a[1] - b[1], 0) for a, b in zip(points, points[1:], strict=False))
    return dropped / span


def last_restock(points: list[tuple[datetime, int]]) -> datetime | None:
    """Time of the last rise bigger than max(5 units, 2 % of the previous stock)."""
    found = None
    for before, after in zip(points, points[1:], strict=False):
        if after[1] - before[1] > max(5, 0.02 * before[1]):
            found = after[0]
    return found


def level_for(stock: int | None, days_left: float | None, settings: Settings) -> str:
    """ok | watch | risk | critical | out | unknown for a stock and its days of coverage."""
    if stock is None:
        return "unknown"
    if stock <= 0:
        return "out"
    if stock < settings.stock_min_units:
        return "critical"
    if days_left is None:
        return "ok"
    if days_left < settings.stock_critical_days:
        return "critical"
    if days_left < settings.stock_risk_days:
        return "risk"
    if days_left < settings.stock_watch_days:
        return "watch"
    return "ok"


def _days_left(stock: int | None, pending: int, per_day: float | None) -> float | None:
    if stock is None or not per_day:
        return None
    return round(max(stock - pending, 0) / per_day, 1)


BOGOTA = timezone(timedelta(hours=-5))  # no daylight saving: a fixed offset needs no tzdata


def runs_out_on(now: datetime, days_left: float | None, level: str) -> str | None:
    """Estimated day the stock runs out (YYYY-MM-DD, Bogotá); today when already out."""
    if level == "out":
        return now.astimezone(BOGOTA).date().isoformat()
    if days_left is None:
        return None
    return (now + timedelta(days=days_left)).astimezone(BOGOTA).date().isoformat()


def _speed(market: float | None, own: float) -> float | None:
    values = [v for v in (market, own) if v]
    return round(max(values), 1) if values else None


# --- snapshots -----------------------------------------------------------------------------


async def take_snapshot(
    session: AsyncSession, dropi: DropiClient, settings: Settings, now: datetime | None = None
) -> int:
    """Read the supplier's stock of every mapped product and store it. Returns rows written.

    Dropi is asked first: if it fails nothing is written. Rows older than STOCK_KEEP_DAYS go.
    """
    now = now or datetime.now(UTC)
    products = settings.product_map
    wanted = {pid: key for key, pid in products.items()}
    found = await dropi.product_stock(wanted) if wanted else {}
    rows = 0
    for key, pid in products.items():
        item = found.get(pid)
        if item is None:
            continue
        session.add(StockSnapshot(
            product_key=key, dropi_product_id=pid, variation_id=None,
            label=(item.name or "")[:120], stock=int(item.stock), taken_at=now,
        ))
        rows += 1
        if key not in settings.variable_keys:
            continue
        for vid, (units, label) in item.variations.items():
            session.add(StockSnapshot(
                product_key=key, dropi_product_id=pid, variation_id=vid,
                label=(label or "")[:120], stock=int(units), taken_at=now,
            ))
            rows += 1
    await session.execute(
        delete(StockSnapshot).where(
            StockSnapshot.taken_at < now - timedelta(days=settings.stock_keep_days)
        )
    )
    await session.commit()
    return rows


# --- our own sales -------------------------------------------------------------------------


def _order_lines(order: Order, settings: Settings) -> list[tuple[int, int | None, int]]:
    """(Dropi product id, variation id, units) per mapped line; an unmapped line is skipped
    on its own, so it never hides the rest of the order."""
    out = []
    for item in (order.raw or {}).get("line_items") or []:
        single = Order(raw={"line_items": [item]}, total=0)
        mapped = dropi_products(single, settings)
        if not mapped:
            continue
        line = mapped[0]
        out.append((int(line["id"]), line.get("variation_id"), int(line["quantity"])))
    return out


class Demand:
    """Units of our orders per Dropi product and variation."""

    def __init__(self) -> None:
        self.product: dict[int, int] = {}
        self.variation: dict[tuple[int, int], int] = {}

    def add(self, pid: int, vid: int | None, units: int) -> None:
        self.product[pid] = self.product.get(pid, 0) + units
        if vid is not None:
            self.variation[(pid, vid)] = self.variation.get((pid, vid), 0) + units


async def _demand(session: AsyncSession, settings: Settings, now: datetime) -> tuple[
    Demand, Demand, Demand
]:
    """(sold in the stock window, sold in the last 30 days, pending in Dropi)."""
    window = Demand()
    month = Demand()
    pending = Demand()
    since = now - timedelta(days=max(settings.stock_window_days, VARIATION_WINDOW_DAYS))
    query = select(Order).where(Order.created_at >= since, Order.is_test.is_(False))
    for order in (await session.execute(query)).scalars():
        lines = _order_lines(order, settings)
        created = _aware(order.created_at)
        if order.status not in NOT_SOLD:
            for pid, vid, units in lines:
                month.add(pid, vid, units)
                if created >= now - timedelta(days=settings.stock_window_days):
                    window.add(pid, vid, units)
        if order.status in PENDING_STATUSES and not order.dropi_order_id:
            for pid, vid, units in lines:
                pending.add(pid, vid, units)
    return window, month, pending


# --- the assessment ------------------------------------------------------------------------


def _worst(levels: list[str]) -> str:
    return min(levels, key=lambda lv: RANK[lv])


async def assess(
    session: AsyncSession, settings: Settings, now: datetime | None = None
) -> dict[str, Any]:
    """The thermometer of every mapped product (the contract of GET /api/stock)."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=max(settings.stock_window_days, HISTORY_DAYS))
    snaps = (
        await session.execute(
            select(StockSnapshot)
            .where(StockSnapshot.taken_at >= since)
            .order_by(StockSnapshot.taken_at, StockSnapshot.id)
        )
    ).scalars().all()
    series: dict[tuple[int, int | None], list[StockSnapshot]] = {}
    for snap in snaps:
        series.setdefault((snap.dropi_product_id, snap.variation_id), []).append(snap)
    window, month, pending = await _demand(session, settings, now)
    window_days = max(settings.stock_window_days, 1)
    window_start = now - timedelta(days=settings.stock_window_days)

    def points(key: tuple[int, int | None]) -> list[tuple[datetime, int]]:
        return [(_aware(s.taken_at), s.stock) for s in series.get(key, [])
                if _aware(s.taken_at) >= window_start]

    latest = max((_aware(s.taken_at) for s in snaps), default=None)
    products = []
    for key, pid in settings.product_map.items():
        rows = series.get((pid, None), [])
        stale = bool(rows and latest and _aware(rows[-1].taken_at) < latest - STALE_AFTER)
        stock = rows[-1].stock if rows else None
        market = drawdown_per_day(points((pid, None)))
        own = round(window.product.get(pid, 0) / window_days, 1)
        per_day = _speed(market, own)
        waiting = pending.product.get(pid, 0)
        days_left = _days_left(stock, waiting, per_day)
        own_level = level_for(stock, days_left, settings)

        variations = []
        if key in settings.variable_keys:
            sold = sorted(vid for (p, vid) in month.variation if p == pid)
            for vid in sold:
                vrows = series.get((pid, vid), [])
                if not vrows:
                    continue
                vstock = vrows[-1].stock
                vown = round(window.variation.get((pid, vid), 0) / window_days, 1)
                vspeed = _speed(drawdown_per_day(points((pid, vid))), vown)
                vdays = _days_left(vstock, pending.variation.get((pid, vid), 0), vspeed)
                vlevel = level_for(vstock, vdays, settings)
                variations.append({
                    "id": vid, "label": vrows[-1].label, "stock": vstock,
                    "per_day": vspeed, "days_left": vdays,
                    "runs_out_on": runs_out_on(now, vdays, vlevel), "level": vlevel,
                })
        level = _worst([own_level, *(v["level"] for v in variations)])
        if stale:  # Dropi stopped returning it: the old stock is not a current reading
            level = "unknown"
        products.append({
            "key": key,
            "name": (rows[-1].label if rows and rows[-1].label else key),
            "dropi_product_id": pid,
            "stock": stock,
            "pending_units": waiting,
            "market_per_day": None if market is None else round(market, 1),
            "own_per_day": own,
            "per_day": per_day,
            "days_left": days_left,
            "runs_out_on": runs_out_on(now, days_left, level),
            "level": level,
            "level_label": LABELS[level],
            "action": STALE_ACTION if stale else ACTIONS[level],
            "last_restock_at": _iso(last_restock(points((pid, None)))),
            "history": [{"t": _iso(_aware(s.taken_at)), "stock": s.stock}
                        for s in rows if _aware(s.taken_at) >= now - timedelta(days=HISTORY_DAYS)],
            "variations": variations,
        })
    products.sort(key=lambda p: (RANK[p["level"]], p["days_left"] is None, p["days_left"] or 0))
    taken = max((_aware(s.taken_at) for s in snaps), default=None)
    return {
        "taken_at": _iso(taken),
        "products": products,
        "thresholds": {
            "watch_days": settings.stock_watch_days,
            "risk_days": settings.stock_risk_days,
            "critical_days": settings.stock_critical_days,
            "min_units": settings.stock_min_units,
        },
    }


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


# --- alerts --------------------------------------------------------------------------------


def _push_body(product: dict[str, Any]) -> str:
    stock, days = product["stock"] or 0, product["days_left"]
    if product["level"] == "out" or stock <= 0:
        head = "Sin stock (0 u.)."
    elif days is None:
        head = f"Quedan {stock} u."
    else:
        head = f"Quedan ~{round(days)} {'día' if round(days) == 1 else 'días'} ({stock} u.)."
    return f"{head} {product['action']}."


async def notify_changes(
    session: AsyncSession, settings: Settings, assessment: dict[str, Any]
) -> list[str]:
    """Push once when a product gets worse (risk, critical, out) or recovers (ok, watch).

    The last level per product lives in the `stock_levels` setting; the same level never
    notifies twice. Returns the keys notified."""
    row = await session.get(Setting, LEVELS_KEY)
    previous: dict[str, str] = dict(row.value) if row else {}
    current: dict[str, str] = dict(previous)
    notified = []
    for product in assessment["products"]:
        key, level = product["key"], product["level"]
        before = previous.get(key, "unknown")
        current[key] = level
        name = key.title()
        payload = None
        if level in BAD and RANK[level] < RANK.get(before, RANK["unknown"]):
            payload = {"title": f"{PUSH_TITLES[level]}: {name}", "body": _push_body(product)}
        elif level in GOOD and before in BAD:
            payload = {
                "title": f"Stock repuesto: {name}",
                "body": f"{product['level_label']}: {product['stock']} u. en Dropi. "
                        f"{product['action']}.",
            }
        if payload:
            await push.send_push(session, settings, {**payload, "url": "/stock"})
            notified.append(key)
    if current != previous:
        if row is None:
            session.add(Setting(key=LEVELS_KEY, value=current))
        else:
            row.value = current
        await session.commit()
    return notified
