"""Metrics: real numbers per product and in total, from Shopify, Dropi and Meta.

Why: the owner decides what to scale or pause from profit, not from Meta's own numbers. Sales
come from our orders (Shopify), the outcome from `Order.status` (Dropi) and the ad spend from
`ad_spend_daily` (Meta). Each peso of spend is charged to the product its campaign advertises.
How: orders of the period become one `Line` per product (`split_order`, `line_economics`);
`aggregate` turns lines plus Meta numbers into a MetricSet; `compute` builds the whole report
(the contract of GET /api/metrics). The definitions are in PLAN_METRICS.md.
Invariants:
- Period = Bogotá calendar dates (UTC-5). An order belongs to the period by its `created_at`
  date, spend by the Meta insight date; the outcome of an order is its status NOW (cohorts).
- Products are never mixed: a multi-product order is split by line (revenue and freight in
  proportion to price x quantity, in whole pesos that add up exactly); an unmapped line is "otros".
- An order counts once per product it contains, and once in the totals.
- Cancelled orders are excluded from sales; test orders from everything.
- Campaign -> product: manual setting, else name aliases (exactly one product must match), else
  "sin_asignar". Unassigned spend is subtracted in the totals; "ignore" spend is dropped.
- Money is int COP. Rates (ctr, cancel/return/effectiveness/conversion) are percentages 0-100 with
  one decimal; roas and frequency keep two decimals. A division by zero is null, never 0.
- profit_real counts closed outcomes only; the delivery probability p is a fraction (0-1)
  internally: this product's effectiveness over the last 60 days, else the default.
Tests: tests/test_metrics.py
"""

import math
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import AdSpendDaily, Order, OrderEvent, OrderStatus, Setting
from app.services.conversations import format_cop
from app.services.meta_ads import BOGOTA, SYNCED_KEY, today_bogota
from app.services.risk import dropi_products

CAMPAIGN_SETTING = "campaign_products"
STATUS_SYNC_SETTING = "last_status_sync"
OTROS = "otros"
UNASSIGNED = "sin_asignar"
IGNORE = "ignore"
WINDOW_DAYS = 60
MAX_DAYS = 366
DEFAULT_DAYS = 7

DISPLAY_NAMES = {
    "candela": "Crema Candela",
    "bloom": "Lámpara Bloom",
    "olla freidora": "Olla freidora de aire",
    "kit figura": "Kit Figura",
    "polo": "Polo Piqué Premium",
    OTROS: "Otros productos",
}

NOTES = ["El alcance y la frecuencia son aproximados al sumar varios días."]

# Every OrderStatus member is listed (a test checks it). `test` is also is_test.
BUCKETS: dict[OrderStatus, str] = {
    OrderStatus.CANCELLED: "cancelled",
    OrderStatus.TEST: "test",
    OrderStatus.RECEIVED: "pre",
    OrderStatus.VALIDATED: "pre",
    OrderStatus.NEEDS_INFO: "pre",
    OrderStatus.AWAITING_CONFIRMATION: "pre",
    OrderStatus.CONFIRMED: "pre",
    OrderStatus.EXCEPTION: "pre",
    OrderStatus.AWAITING_GUIDE: "pre",
    OrderStatus.DISPATCHED: "transit",
    OrderStatus.IN_TRANSIT: "transit",
    OrderStatus.AT_OFFICE: "transit",
    OrderStatus.INCIDENT: "transit",
    OrderStatus.RETURNING: "returned",
    OrderStatus.RETURNED: "returned",
    OrderStatus.DELIVERED: "delivered",
}
SALE_BUCKETS = ("pre", "transit", "returned", "delivered")


def bucket_of(status: OrderStatus, is_test: bool = False) -> str:
    """cancelled | test | pre | transit | returned | delivered."""
    return "test" if is_test else BUCKETS[status]


# --- money helpers ------------------------------------------------------------------------


def apportion(total: int, weights: list[float]) -> list[int]:
    """Split `total` into whole pesos in proportion to `weights` (equal when all are zero);
    the parts always add up to `total` (largest remainder)."""
    count = len(weights)
    if count == 0:
        return []
    weight_sum = sum(weights)
    if weight_sum <= 0:
        weights, weight_sum = [1.0] * count, float(count)
    raw = [total * w / weight_sum for w in weights]
    parts = [math.floor(r) for r in raw]
    order = sorted(range(count), key=lambda i: (-(raw[i] - parts[i]), i))
    for i in order[: total - sum(parts)]:
        parts[i] += 1
    return parts


def _div(num: float, den: float) -> float | None:
    return None if not den else num / den


def _money(value: float | None) -> int | None:
    return None if value is None else round(value)


def _pct(num: float, den: float) -> float | None:
    return None if not den else round(num / den * 100, 1)


def _ratio(num: float, den: float) -> float | None:
    return None if not den else round(num / den, 2)


# --- order lines --------------------------------------------------------------------------


@dataclass(slots=True)
class Part:
    key: str
    dropi_id: int | None
    units: int
    weight: float  # price x quantity (revenue and freight are split in this proportion)


@dataclass(slots=True)
class Split:
    """One product's share of one order."""

    key: str
    dropi_id: int | None
    units: int
    revenue: int
    freight: int


@dataclass(slots=True)
class Line:
    """A Split with its day, bucket and economics. All money is int COP."""

    order_id: int
    day: date
    key: str
    bucket: str
    units: int
    revenue: int
    freight: int
    freight_estimated: bool
    product_cost: int
    cost_known: bool
    commission: int
    mapped: bool

    @property
    def margin(self) -> int:
        """What we keep if the order is delivered."""
        return self.revenue - self.product_cost - self.freight - self.commission

    def return_loss(self, factor: float) -> int:
        """What we lose if the order comes back."""
        return round(self.freight * factor)


def order_parts(order: Order, settings: Settings) -> list[Part]:
    """The order's lines as parts per product key, mapped one by one like the stock module.
    An unmapped line (or an order without lines) is key "otros". Same key = merged."""
    by_id: dict[int, str] = {}
    for key, pid in settings.product_map.items():
        by_id.setdefault(pid, key)
    parts: dict[str, Part] = {}
    items = [i for i in (order.raw or {}).get("line_items") or [] if isinstance(i, dict)]
    for item in items:
        try:
            price = float(item.get("price") or 0)
            qty = int(item.get("quantity") or 1)
            mapped = dropi_products(Order(raw={"line_items": [item]}, total=0), settings)
        except (TypeError, ValueError):
            price, qty, mapped = 0.0, 1, None
        if mapped:
            pid = int(mapped[0]["id"])
            key: str = by_id.get(pid, OTROS)
            dropi_id: int | None = pid
        else:
            key, dropi_id = OTROS, None
        part = parts.setdefault(key, Part(key, dropi_id, 0, 0.0))
        part.units += qty
        part.weight += price * qty
    if not parts:
        parts[OTROS] = Part(OTROS, None, max(int(order.quantity or 1), 1), 1.0)
    return list(parts.values())


def split_order(order: Order, settings: Settings, freight: int) -> list[Split]:
    """Split the order's revenue (its total) and `freight` by line: line price x quantity in
    proportion (equal when prices are missing). Parts add up exactly to the order's figures."""
    parts = order_parts(order, settings)
    weights = [p.weight for p in parts]
    revenue = apportion(round(float(order.total or 0)), weights)
    freights = apportion(int(freight), weights)
    return [
        Split(p.key, p.dropi_id, p.units, rev, fr)
        for p, rev, fr in zip(parts, revenue, freights, strict=True)
    ]


def line_economics(
    split: Split, costs: dict[int, float], settings: Settings
) -> tuple[int, bool, int]:
    """(product_cost, cost_known, commission) of a split. An unknown cost counts as 0."""
    known = split.dropi_id is not None and split.dropi_id in costs
    cost = round(costs[split.dropi_id] * split.units) if known and split.dropi_id else 0
    commission = round(split.revenue * settings.dropi_commission_pct / 100)
    return cost, known, commission


def order_freight(events_data: dict | None, settings: Settings) -> tuple[int, bool]:
    """(freight, estimated) from the order's last risk assessment, else the default."""
    data = events_data or {}
    value = (data.get("profit") or {}).get("freight")
    if value is None:
        value = data.get("freight")
    try:
        if value is not None and float(value) > 0:
            return round(float(value)), False
    except (TypeError, ValueError):
        pass
    return int(settings.metrics_default_freight), True


def build_lines(
    order: Order,
    risk_data: dict | None,
    costs: dict[int, float],
    settings: Settings,
) -> list[Line]:
    """Lines of one order. Test orders give none."""
    bucket = bucket_of(order.status, bool(order.is_test))
    if bucket == "test":
        return []
    freight, estimated = order_freight(risk_data, settings)
    created = order.created_at if order.created_at.tzinfo else order.created_at.replace(tzinfo=UTC)
    day = created.astimezone(BOGOTA).date()
    lines = []
    for split in split_order(order, settings, freight):
        cost, known, commission = line_economics(split, costs, settings)
        lines.append(Line(
            order_id=order.id, day=day, key=split.key, bucket=bucket, units=split.units,
            revenue=split.revenue, freight=split.freight, freight_estimated=estimated,
            product_cost=cost, cost_known=known, commission=commission,
            mapped=split.dropi_id is not None,
        ))
    return lines


# --- campaigns ----------------------------------------------------------------------------


def plain(text: str) -> str:
    """Lower case, no accents, words separated by single spaces."""
    folded = unicodedata.normalize("NFKD", text or "")
    base = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", base).split())


def auto_key(name: str, aliases: dict[str, list[str]], keys: Iterable[str]) -> str | None:
    """The product whose key or alias words appear in the campaign name (whole words).
    None when no product matches or when more than one does (ambiguous)."""
    text = f" {plain(name)} "
    found = set()
    for key in keys:
        words = [key, *aliases.get(key, [])]
        if any(w and f" {plain(w)} " in text for w in words):
            found.add(key)
    return found.pop() if len(found) == 1 else None


def campaign_key(
    campaign_id: str,
    name: str,
    overrides: dict[str, str],
    aliases: dict[str, list[str]],
    keys: list[str],
) -> tuple[str, str]:
    """(product key | "ignore" | "sin_asignar", source "manual" | "auto" | "none").
    A manual choice wins; one that names a product that no longer exists is ignored."""
    manual = overrides.get(campaign_id)
    if manual == IGNORE or manual in keys:
        return str(manual), "manual"
    found = auto_key(name, aliases, keys)
    return (found, "auto") if found else (UNASSIGNED, "none")


# --- aggregation --------------------------------------------------------------------------


@dataclass(slots=True)
class Ads:
    """Sum of Meta rows."""

    spend: int = 0
    impressions: int = 0
    reach: int = 0
    clicks: int = 0
    link_clicks: int = 0
    landing_views: int = 0
    checkouts: int = 0
    meta_purchases: int = 0
    meta_purchase_value: int = 0

    def add(self, row: Any) -> None:
        for name in self.__slots__:
            setattr(self, name, getattr(self, name) + int(getattr(row, name) or 0))


def ad_metrics(ads: Ads) -> dict[str, Any]:
    """The Meta part of a MetricSet."""
    return {
        "spend": ads.spend, "impressions": ads.impressions, "reach": ads.reach,
        "frequency": _ratio(ads.impressions, ads.reach), "clicks": ads.clicks,
        "link_clicks": ads.link_clicks, "landing_views": ads.landing_views,
        "checkouts": ads.checkouts, "meta_purchases": ads.meta_purchases,
        "meta_purchase_value": ads.meta_purchase_value,
        "ctr": _pct(ads.link_clicks, ads.impressions),
        "cpm": _money(_div(ads.spend * 1000, ads.impressions)),
        "cpc": _money(_div(ads.spend, ads.link_clicks)),
        "meta_cpa": _money(_div(ads.spend, ads.meta_purchases)),
        "meta_roas": _ratio(ads.meta_purchase_value, ads.spend),
    }


def aggregate(
    lines: list[Line],
    ads: Ads,
    settings: Settings,
    p_of: Callable[[str], float],
    p_all: float,
) -> dict[str, Any]:
    """MetricSet of `lines` plus `ads`. `p_of(key)` is the delivery probability (fraction) of a
    product, used to project the orders still open; `p_all` drives the break-even CPA.
    Orders are counted once (distinct ids), so a split order is not counted twice."""
    ids: dict[str, set[int]] = {}
    for ln in lines:
        ids.setdefault(ln.bucket, set()).add(ln.order_id)
    count = {b: len(ids.get(b, ())) for b in ("cancelled", *SALE_BUCKETS)}
    sales = [ln for ln in lines if ln.bucket in SALE_BUCKETS]
    orders = sum(count[b] for b in SALE_BUCKETS)
    shipped = count["transit"] + count["returned"] + count["delivered"]
    delivered, returned = count["delivered"], count["returned"]
    revenue = sum(ln.revenue for ln in sales)
    revenue_delivered = sum(ln.revenue for ln in sales if ln.bucket == "delivered")
    margin_delivered = sum(ln.margin for ln in sales if ln.bucket == "delivered")
    return_losses = sum(ln.return_loss(settings.return_loss_factor)
                        for ln in sales if ln.bucket == "returned")
    profit_real = margin_delivered - return_losses - ads.spend
    open_value = 0.0
    for ln in sales:
        if ln.bucket in ("pre", "transit"):
            p = p_of(ln.key)
            open_value += p * ln.margin - (1 - p) * ln.return_loss(settings.return_loss_factor)
    breakeven = None
    if orders:
        avg_margin = sum(ln.margin for ln in sales) / orders
        avg_loss = sum(ln.return_loss(settings.return_loss_factor) for ln in sales) / orders
        breakeven = round(p_all * avg_margin - (1 - p_all) * avg_loss)
    out = ad_metrics(ads)
    out.update({
        "orders": orders, "cancelled": count["cancelled"], "revenue": revenue,
        "units": sum(ln.units for ln in sales), "aov": _money(_div(revenue, orders)),
        "shipped": shipped, "in_transit": count["transit"], "pending": count["pre"],
        "delivered": delivered, "returned": returned, "revenue_delivered": revenue_delivered,
        "cancel_rate": _pct(count["cancelled"], orders + count["cancelled"]),
        "effectiveness": _pct(delivered, delivered + returned),
        "return_rate": _pct(returned, delivered + returned),
        "conversion_rate": _pct(orders, ads.link_clicks),
        "cpa_order": _money(_div(ads.spend, orders)),
        "cpa_shipped": _money(_div(ads.spend, shipped)),
        "cpa_delivered": _money(_div(ads.spend, delivered)),
        "margin_delivered": margin_delivered, "return_losses": return_losses,
        "profit_real": profit_real,
        "profit_projected": round(profit_real + open_value),
        "roas_real": _ratio(revenue_delivered, ads.spend),
        "profit_per_delivered": _money(_div(profit_real, delivered)),
        "breakeven_cpa": breakeven,
    })
    return out


def verdict(m: dict[str, Any]) -> tuple[str, str]:
    """(verdict, one-line Spanish reason) of a product's MetricSet."""
    spend, orders, projected = m["spend"], m["orders"], m["profit_projected"]
    if not orders and not spend:
        return "sin datos", "Sin pedidos ni gasto en el período"
    cpa, breakeven = m["cpa_order"], m["breakeven_cpa"]
    if projected > 0 and spend > 0 and cpa is not None and breakeven is not None \
            and cpa < breakeven * 0.8:
        return "escalar", (
            f"Ganancia proyectada {format_cop(projected)} y el CPA por pedido "
            f"({format_cop(cpa)}) está bajo el de equilibrio ({format_cop(breakeven)})"
        )
    if projected >= 0:
        return "mantener", (
            f"Ganancia proyectada {format_cop(projected)}: rentable, sin margen para escalar"
        )
    if spend > 0:
        return "revisar", (
            f"Ganancia proyectada {format_cop(projected)} con {format_cop(spend)} de gasto: "
            "revisa el anuncio o pausa"
        )
    return "sin datos", "Pérdidas por devoluciones sin gasto en el período"


# --- the report ---------------------------------------------------------------------------


def parse_range(
    start: str | date | None, end: str | date | None, today: date
) -> tuple[date, date]:
    """Inclusive range; default the last 7 days including today. ValueError (Spanish) if bad."""
    try:
        first = date.fromisoformat(start) if isinstance(start, str) and start else start
        last = date.fromisoformat(end) if isinstance(end, str) and end else end
    except ValueError:
        raise ValueError("Fecha inválida: usa AAAA-MM-DD") from None
    last = last or today
    first = first or last - timedelta(days=DEFAULT_DAYS - 1)
    if first > last:
        raise ValueError("La fecha inicial es posterior a la final")
    if (last - first).days + 1 > MAX_DAYS:
        raise ValueError(f"El período máximo es de {MAX_DAYS} días")
    return first, last


def _utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=BOGOTA).astimezone(UTC)


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()


async def _setting_at(session: AsyncSession, key: str) -> str | None:
    row = await session.get(Setting, key)
    value = (row.value or {}).get("at") if row else None
    return str(value) if value else None


async def overrides_of(session: AsyncSession) -> dict[str, str]:
    row = await session.get(Setting, CAMPAIGN_SETTING)
    return {str(k): str(v) for k, v in (row.value or {}).items()} if row else {}


async def _risk_data(session: AsyncSession, order_ids: list[int]) -> dict[int, dict]:
    """Data of each order's LAST risk_assessed event."""
    found: dict[int, dict] = {}
    for i in range(0, len(order_ids), 500):
        chunk = order_ids[i : i + 500]
        query = (
            select(OrderEvent.order_id, OrderEvent.data)
            .where(OrderEvent.type == "risk_assessed", OrderEvent.order_id.in_(chunk))
            .order_by(OrderEvent.id)
        )
        for order_id, data in (await session.execute(query)).all():
            found[order_id] = data or {}
    return found


def _catalog_costs() -> dict[int, float]:
    """Dropi catalog costs already fetched by the risk rules (the `product_costs` cache)."""
    from app.services import dropi_mcp

    return {pid: cost for pid, (cost, _at) in dropi_mcp._COST_CACHE.items()}


def probability(lines: list[Line], key: str | None, settings: Settings) -> float:
    """Delivered / (delivered + returned) of closed orders (fraction); the default when none."""
    ids: dict[str, set[int]] = {"delivered": set(), "returned": set()}
    for ln in lines:
        if ln.bucket in ids and (key is None or ln.key == key):
            ids[ln.bucket].add(ln.order_id)
    done, back = len(ids["delivered"]), len(ids["returned"])
    return done / (done + back) if done + back else settings.default_delivery_probability / 100


async def compute(
    session: AsyncSession,
    settings: Settings,
    start: date,
    end: date,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The report of GET /api/metrics for the Bogotá dates start..end (inclusive)."""
    now = now or datetime.now(UTC)
    today = today_bogota(now)
    keys = list(settings.product_map)
    window_start = today - timedelta(days=WINDOW_DAYS - 1)
    low, high = min(start, window_start), max(end, today)

    orders = (
        await session.execute(
            select(Order)
            .where(Order.created_at >= _utc(low), Order.created_at < _utc(high + timedelta(1)))
            .order_by(Order.id)
        )
    ).scalars().all()
    risk = await _risk_data(session, [o.id for o in orders])
    costs = {**_catalog_costs(), **settings.product_cost_map}  # our own costs win
    all_lines: list[Line] = []
    for order in orders:
        all_lines.extend(build_lines(order, risk.get(order.id), costs, settings))
    period = [ln for ln in all_lines if start <= ln.day <= end]
    window = [ln for ln in all_lines if window_start <= ln.day <= today]

    p_key = {k: probability(window, k, settings) for k in {*keys, OTROS}}
    p_all = probability(window, None, settings)

    def p_of(key: str) -> float:
        return p_key.get(key, p_all)

    # --- Meta spend, attributed by campaign
    rows = (
        await session.execute(
            select(AdSpendDaily).where(AdSpendDaily.day >= start, AdSpendDaily.day <= end)
            .order_by(AdSpendDaily.day, AdSpendDaily.id)
        )
    ).scalars().all()
    overrides = await overrides_of(session)
    aliases = settings.campaign_aliases
    latest_name: dict[str, str] = {}
    for row in rows:
        latest_name[row.campaign_id] = row.campaign_name or latest_name.get(row.campaign_id, "")
    resolved = {
        cid: campaign_key(cid, name, overrides, aliases, keys)
        for cid, name in latest_name.items()
    }
    kept = [r for r in rows if resolved[r.campaign_id][0] != IGNORE]
    ads_by_key: dict[str, Ads] = {}
    ads_total = Ads()
    for row in kept:
        ads_by_key.setdefault(resolved[row.campaign_id][0], Ads()).add(row)
        ads_total.add(row)

    def metrics_for(lines: list[Line], ads: Ads, key: str | None = None) -> dict[str, Any]:
        p_self = p_of(key) if key else p_all
        return aggregate(lines, ads, settings, (lambda _k: p_self) if key else p_of, p_self)

    # --- per product
    present = {ln.key for ln in period}
    shown = [*keys, *([OTROS] if OTROS in present else [])]
    products = []
    for key in shown:
        m = metrics_for([ln for ln in period if ln.key == key], ads_by_key.get(key, Ads()), key)
        word, reason = verdict(m)
        products.append({"key": key, "name": DISPLAY_NAMES.get(key, key.title()), **m,
                         "verdict": word, "verdict_reason": reason})
    products.sort(key=lambda p: (-p["spend"], -p["revenue"]))
    totals = metrics_for(period, ads_total)

    # --- campaigns
    by_campaign: dict[str, Ads] = {}
    for row in rows:
        by_campaign.setdefault(row.campaign_id, Ads()).add(row)
    campaigns = []
    for cid, ads in by_campaign.items():
        key, source = resolved[cid]
        campaigns.append({
            "id": cid, "name": latest_name[cid], "product_key": key, "source": source,
            "spend": ads.spend, "impressions": ads.impressions, "link_clicks": ads.link_clicks,
            "meta_purchases": ads.meta_purchases, "ctr": _pct(ads.link_clicks, ads.impressions),
            "cpm": _money(_div(ads.spend * 1000, ads.impressions)),
            "cpc": _money(_div(ads.spend, ads.link_clicks)),
            "meta_cpa": _money(_div(ads.spend, ads.meta_purchases)),
        })
    campaigns.sort(key=lambda c: (-c["spend"], c["name"]))
    loose = [c for c in campaigns if c["product_key"] == UNASSIGNED]
    unassigned = {"spend": sum(c["spend"] for c in loose), "campaigns": len(loose)}

    # --- daily series
    daily = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        day_ads = Ads()
        for row in kept:
            if row.day == day:
                day_ads.add(row)
        m = metrics_for([ln for ln in period if ln.day == day], day_ads)
        daily.append({
            "date": day.isoformat(), "spend": m["spend"], "orders": m["orders"],
            "delivered": m["delivered"], "returned": m["returned"], "revenue": m["revenue"],
            "profit_real": m["profit_real"],
        })

    # --- data quality (orders that count as sales)
    sold = [ln for ln in period if ln.bucket in SALE_BUCKETS]
    quality = {
        "missing_cost_orders": len({ln.order_id for ln in sold if not ln.cost_known}),
        "estimated_freight_orders": len({ln.order_id for ln in sold if ln.freight_estimated}),
        "unmapped_lines": sum(1 for ln in sold if not ln.mapped),
        "warnings": [],
    }
    warnings: list[str] = quality["warnings"]  # type: ignore[assignment]
    if not settings.meta_configured and not rows:
        warnings.append(
            "Meta no está conectado: el gasto y la ganancia real no incluyen publicidad."
        )
    if unassigned["spend"]:
        warnings.append(
            f"{format_cop(unassigned['spend'])} de gasto en {unassigned['campaigns']} "
            "campaña(s) sin producto: se resta de la ganancia total; asígnalas en Campañas."
        )
    if quality["missing_cost_orders"]:
        warnings.append(
            f"{quality['missing_cost_orders']} pedido(s) sin costo de producto conocido: "
            "su margen está sobrestimado."
        )
    if quality["estimated_freight_orders"]:
        warnings.append(
            f"{quality['estimated_freight_orders']} pedido(s) sin flete real: se usó "
            f"{format_cop(settings.metrics_default_freight)} estimado."
        )
    if quality["unmapped_lines"]:
        warnings.append(
            f"{quality['unmapped_lines']} línea(s) de pedido sin producto en Dropi: van a «Otros»."
        )

    last_order = (await session.execute(select(func.max(Order.created_at)))).scalar()
    return {
        "period": {"from": start.isoformat(), "to": end.isoformat(),
                   "days": (end - start).days + 1},
        "sources": {
            "meta_configured": settings.meta_configured or settings.demo_mode,
            "meta_synced_at": await _setting_at(session, SYNCED_KEY),
            "dropi_synced_at": await _setting_at(session, STATUS_SYNC_SETTING),
            "orders_last_at": _iso(last_order),
        },
        "totals": totals,
        "products": products,
        "unassigned": unassigned,
        "campaigns": campaigns,
        "daily": daily,
        "data_quality": quality,
        "notes": list(NOTES),
        "product_keys": keys,
    }
