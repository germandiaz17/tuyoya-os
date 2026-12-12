"""Carrier study: score every carrier on real outcomes and use it to choose the carrier of an order.

Why: the cheapest carrier is not always the one that delivers. Dropi's history (every order of the
account, also from before TuyOS) plus our own orders tell how often each carrier delivers, per
city, department and nationally, so the choice can go for the best chance of delivery without
paying absurd extra freight.
How: `sync_history` copies Dropi's orders (MCP `list_orders`) into `carrier_outcomes`;
`build_scores` turns closed outcomes into tallies; `smoothed` shrinks them (city -> department ->
national -> prior); `rank_quotes` is the pure choice policy; `compute_report` is the contract of
GET /api/carriers (see app/api/carriers.py); `cached_scores` feeds `risk.choose_carrier`.
Invariants:
- Carrier names go through `normalize_carrier` and places through `normalize_place`, everywhere
  (quotes, Dropi rows, TuyOS orders). Nothing compares raw carrier text.
- Smoothed p of a level = (delivered + k * p_parent) / (closed + k), k = CARRIER_PRIOR_STRENGTH;
  parent of city = department, of department = national, of national = DEFAULT_DELIVERY_PROBABILITY
  (the prior). A level with no closed orders is skipped; the level reported is the deepest used.
- Only closed outcomes (delivered, returned) count for p. In flight, cancelled and other do not.
- `rank_quotes` is pure: same inputs, same order. It never puts a negative expected value first
  when another quote has a positive one (policies "entrega" and "ganancia").
- Money is int COP; rates are percentages 0-100 with one decimal; unknown is null, never 0.
- The sync is idempotent (upsert by dropi_order_id) and only reads Dropi.
On failure: a Dropi error propagates out of `sync_history` before anything is written; scores that
cannot be loaded are None (the choice falls back to the cheapest carrier).
Tests: tests/test_carriers.py
"""

import logging
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import CarrierOutcome, Order, OrderStatus, Setting
from app.services.conversations import format_cop
from app.services.dropi import CarrierQuote
from app.services.dropi_status import classify, normalize
from app.services.meta_ads import BOGOTA, today_bogota

log = logging.getLogger(__name__)

SYNCED_KEY = "carrier_synced_at"
BACKFILL_DAYS = 180
DAILY_DAYS = 30
SCORE_DAYS = 180  # window of the history that feeds the choice
CACHE_SECONDS = 600
CHUNK = 400  # ids per IN (...) query

POLICIES = ("entrega", "ganancia", "barata")
LEVELS = ("previo", "nacional", "departamento", "ciudad")  # shallow -> deep
CLOSED = ("delivered", "returned")
BUCKETS = ("delivered", "returned", "in_flight", "cancelled", "other")

NOTES = [
    "Los envíos de Dropi anteriores a TuyOS no traen el rastro de novedades ni de oficina: "
    "solo se ve el estado actual, así que esas tasas se quedan cortas.",
    "Con pocos envíos cerrados la probabilidad se acerca a la de referencia; mira la confianza.",
]

# --- names ----------------------------------------------------------------------------------

DISPLAY = {
    "ENVIA": "Envía",
    "INTERRAPIDISIMO": "Inter",
    "COORDINADORA": "Coordinadora",
    "SERVIENTREGA": "Servientrega",
    "TCC": "TCC",
    "VELOCES": "Veloces",
}
# (marker found in the plain upper-case text, canonical name); first match wins.
_ALIASES = (
    ("INTERRAP", "INTERRAPIDISIMO"),
    ("INTER RAP", "INTERRAPIDISIMO"),
    ("INTERAPID", "INTERRAPIDISIMO"),
    ("INTERRAPDISIMO", "INTERRAPIDISIMO"),
    ("SERVIENTREGA", "SERVIENTREGA"),
    ("COORDINADORA", "COORDINADORA"),
    ("VELOCES", "VELOCES"),
)


def _plain_upper(text: Any) -> str:
    folded = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(c for c in folded if not unicodedata.combining(c)).upper()
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", plain).split())


def normalize_carrier(name: Any) -> str:
    """Canonical carrier name: "Interrapidísimo", "INTER RAPIDISIMO" -> "INTERRAPIDISIMO";
    "Envía" -> "ENVIA". Unknown carriers keep their plain upper-case name; empty stays ""."""
    text = _plain_upper(name)
    if not text:
        return ""
    for marker, canonical in _ALIASES:
        if marker in text:
            return canonical
    words = text.split()
    if words[0] == "ENVIA" and len(words) <= 2:  # "ENVIA", "ENVIA COLVANES"
        return "ENVIA"
    if words[0] == "TCC":
        return "TCC"
    return text[:64]


def carrier_label(name: Any) -> str:
    """Short Spanish name for messages ("INTERRAPIDISIMO" -> "Inter")."""
    key = normalize_carrier(name)
    return DISPLAY.get(key) or key.title()


def normalize_place(text: Any) -> str:
    """City or department as plain upper-case text: "Bogotá D.C." -> "BOGOTA"."""
    plain = _plain_upper(text)
    plain = re.sub(r"\bD C\b", "", plain)
    return " ".join(plain.split())[:120]


_ACCENTED = {normalize_place(n): n for n in (
    "Atlántico", "Bogotá", "Bolívar", "Boyacá", "Caquetá", "Chocó", "Córdoba", "Guainía",
    "Quindío", "San Andrés", "Vaupés", "Medellín", "Bogotá D.C.")}


def place_label(text: str) -> str:
    """Display name of a normalized place ("ATLANTICO" -> "Atlántico", "TOLIMA" -> "Tolima")."""
    return _ACCENTED.get(text) or text.title()


# --- tallies and smoothing (pure) -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tally:
    delivered: int = 0
    closed: int = 0  # delivered + returned


@dataclass(slots=True)
class CarrierScores:
    """Closed outcomes per carrier at three levels (keys are normalized names)."""

    national: dict[str, Tally] = field(default_factory=dict)
    department: dict[tuple[str, str], Tally] = field(default_factory=dict)
    city: dict[tuple[str, str], Tally] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not any(t.closed for t in self.national.values())


@dataclass(frozen=True, slots=True)
class Smoothed:
    p: float  # fraction 0-1
    level: str  # one of LEVELS
    sample: int  # closed orders at the level used (0 for "previo")


def shrink(delivered: int, closed: int, parent: float, k: float) -> float:
    """Beta shrinkage toward the parent probability: (d + k*parent) / (n + k)."""
    return (delivered + k * parent) / (closed + k)


def smoothed(scores: CarrierScores, carrier: str, city: str, department: str,
             prior: float, k: float) -> Smoothed:
    """p(delivery) of a carrier for a destination: national shrinks to the prior, department to
    national, city to department. A level without closed orders is skipped."""
    key = normalize_carrier(carrier)
    p, level, sample = prior, "previo", 0
    steps = (
        ("nacional", scores.national.get(key)),
        ("departamento", scores.department.get((key, normalize_place(department)))
         if normalize_place(department) else None),
        ("ciudad", scores.city.get((key, normalize_place(city)))
         if normalize_place(city) else None),
    )
    for name, tally in steps:
        if tally is not None and tally.closed > 0:
            p = shrink(tally.delivered, tally.closed, p, k)
            level, sample = name, tally.closed
    return Smoothed(p, level, sample)


def build_scores(outcomes: list["Outcome"]) -> CarrierScores:
    """Tallies of the closed outcomes. Department level only counts rows with a department."""
    delivered: dict[Any, int] = defaultdict(int)
    closed: dict[Any, int] = defaultdict(int)
    for row in outcomes:
        if row.bucket not in CLOSED or not row.carrier:
            continue
        keys: list[tuple[str, Any]] = [("n", row.carrier)]
        if row.department:
            keys.append(("d", (row.carrier, row.department)))
        if row.city:
            keys.append(("c", (row.carrier, row.city)))
        for key in keys:
            closed[key] += 1
            delivered[key] += row.bucket == "delivered"
    scores = CarrierScores()
    for key, n in closed.items():
        tally = Tally(delivered[key], n)
        if key[0] == "n":
            scores.national[key[1]] = tally
        elif key[0] == "d":
            scores.department[key[1]] = tally
        else:
            scores.city[key[1]] = tally
    return scores


# --- the choice policy (pure) ---------------------------------------------------------------


@dataclass(slots=True)
class RankedQuote:
    quote: CarrierQuote
    carrier: str  # as quoted
    key: str  # normalized
    cost: float
    p: float  # fraction 0-1, smoothed for the order's city / department
    level: str
    sample: int
    expected_value: float
    reason: str = ""
    chosen: bool = False

    def as_dict(self) -> dict:
        """JSON shape: p in % with one decimal, money in whole COP."""
        return {
            "carrier": self.carrier, "cost": round(self.cost), "p": round(self.p * 100, 1),
            "level": self.level, "sample": self.sample,
            "expected_value": round(self.expected_value), "chosen": self.chosen,
            "reason": self.reason,
        }


def policy_of(settings: Settings) -> str:
    policy = str(getattr(settings, "carrier_policy", "") or "").strip().lower()
    return policy if policy in POLICIES else "entrega"


def expected_value(p: float, total: float, goods: float, cost: float, factor: float) -> float:
    """p x margin - (1 - p) x return loss; margin = total - product cost - freight and the
    return loss = freight x RETURN_LOSS_FACTOR (same economics as the risk rule R7)."""
    margin = total - goods - cost
    return p * margin - (1 - p) * cost * factor


def rank_quotes(order: Any, quotes: list[CarrierQuote], scores: CarrierScores,
                settings: Settings, goods_cost: float | None = None) -> list[RankedQuote]:
    """Rank the quotes best first by the policy (CARRIER_POLICY). Pure.

    `order` needs `city`, `department` and `total`. `goods_cost` is what the products cost us
    (None = unknown, taken as 0, so expected values are then optimistic).
    - "entrega": highest smoothed p; quotes within CARRIER_P_TIE points of the best go to the
      higher expected value, then the cheaper. Quotes with negative expected value are only
      considered when none has a positive one.
    - "ganancia": highest expected value (ties: cheaper).
    - "barata": cheapest (ties keep the quoted order).
    A carrier with no data gets the prior (DEFAULT_DELIVERY_PROBABILITY) at level "previo".
    """
    prior = settings.default_delivery_probability / 100
    k = max(float(settings.carrier_prior_strength), 0.0)
    total = float(order.total or 0)
    goods = float(goods_cost or 0)
    ranked: list[RankedQuote] = []
    for quote in quotes:
        sm = smoothed(scores, quote.carrier, order.city, order.department, prior, k)
        ev = expected_value(sm.p, total, goods, float(quote.cost), settings.return_loss_factor)
        ranked.append(RankedQuote(
            quote, quote.carrier, normalize_carrier(quote.carrier), float(quote.cost),
            sm.p, sm.level, sm.sample, ev,
        ))
    policy = policy_of(settings)
    if policy == "barata":
        ranked.sort(key=lambda r: r.cost)
    elif policy == "ganancia":
        ranked.sort(key=lambda r: (-r.expected_value, r.cost))
    else:
        ranked = _by_delivery(ranked, settings.carrier_p_tie / 100)
    return ranked


def _by_delivery(ranked: list[RankedQuote], tie: float) -> list[RankedQuote]:
    positive = [r for r in ranked if r.expected_value > 0]
    pool = positive or list(ranked)
    best = max(r.p for r in pool)
    close = [r for r in pool if best - r.p <= tie + 1e-9]
    close.sort(key=lambda r: (-r.expected_value, r.cost, -r.p))
    taken = {id(r) for r in close}
    rest = [r for r in pool if id(r) not in taken]
    rest.sort(key=lambda r: (-r.p, -r.expected_value, r.cost))
    in_pool = {id(r) for r in pool}
    out = [r for r in ranked if id(r) not in in_pool]
    out.sort(key=lambda r: (-r.expected_value, -r.p, r.cost))
    return [*close, *rest, *out]


def _place(r: RankedQuote, order: Any) -> str:
    if r.level == "ciudad":
        return str(order.city).strip() or place_label(normalize_place(order.city))
    if r.level == "departamento":
        return str(order.department).strip() or place_label(normalize_place(order.department))
    return "todo el país"


def _evidence(r: RankedQuote, order: Any, prior_pct: float) -> str:
    if r.level == "previo":
        return f"sin historial, se usa el {prior_pct:.0f} % de referencia"
    return f"{r.p * 100:.0f} % de entrega en {_place(r, order)} (n={r.sample})"


def explain(ranked: list[RankedQuote], chosen: RankedQuote, order: Any, settings: Settings,
            why: str = "") -> str:
    """Spanish reason for the choice, e.g. "Envía: 84 % de entrega en Tolima (n=12) vs Inter
    61 %; cuesta $1.200 más". `why` overrides the policy sentence (office pickup rules)."""
    name = carrier_label(chosen.carrier)
    if why:
        return f"{name}: {why}"
    others = [r for r in ranked if r is not chosen]
    if not others:
        return f"{name}: única transportadora cotizada"
    policy = policy_of(settings)
    prior_pct = float(settings.default_delivery_probability)
    if policy == "barata":
        return f"{name}: la más barata ({format_cop(chosen.cost)})"
    if policy == "ganancia":
        return (f"{name}: mayor ganancia esperada ({format_cop(chosen.expected_value)}); "
                f"{_evidence(chosen, order, prior_pct)}")
    rival = max(others, key=lambda r: (r.p, -r.cost))
    text = f"{name}: {_evidence(chosen, order, prior_pct)} vs {carrier_label(rival.carrier)} " \
           f"{rival.p * 100:.0f} %"
    diff = round(chosen.cost - rival.cost)
    if diff > 0:
        text += f"; cuesta {format_cop(diff)} más"
    elif diff < 0:
        text += f"; cuesta {format_cop(-diff)} menos"
    top = max(r.p for r in ranked)
    if top - chosen.p > settings.carrier_p_tie / 100 + 1e-9:
        text += "; evita las que dejan pérdida esperada"
    return text


def finalize(ranked: list[RankedQuote], chosen: RankedQuote, order: Any, settings: Settings,
             why: str = "") -> str:
    """Mark the chosen quote, give every quote its short reason, return the overall reason."""
    prior_pct = float(settings.default_delivery_probability)
    for r in ranked:
        r.chosen = r is chosen
        r.reason = _evidence(r, order, prior_pct)
    chosen.reason = explain(ranked, chosen, order, settings, why)
    return chosen.reason


def choice_record(order: Any, ranked: list[RankedQuote], chosen: RankedQuote,
                  cheapest: CarrierQuote, settings: Settings) -> dict:
    """The `carrier_choice` event payload / API shape."""
    return {
        "policy": policy_of(settings), "chosen": chosen.carrier, "cheapest": cheapest.carrier,
        "reason": chosen.reason, "quotes": [r.as_dict() for r in ranked],
    }


# --- outcomes (rows <-> pure values) --------------------------------------------------------


@dataclass(slots=True)
class Outcome:
    """A `CarrierOutcome` row reduced to what the metrics read."""

    carrier: str
    city: str
    department: str | None
    bucket: str
    created_at: datetime
    closed_at: datetime | None = None
    had_novelty: bool = False
    went_to_office: bool = False
    freight: int | None = None


def to_outcome(row: CarrierOutcome) -> Outcome:
    return Outcome(
        normalize_carrier(row.carrier), normalize_place(row.city),
        normalize_place(row.department) if row.department else None,
        row.status_bucket, _aware(row.created_at), _aware(row.closed_at) if row.closed_at else None,
        bool(row.had_novelty), bool(row.went_to_office), row.freight,
    )


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def bucket_of_status(status: OrderStatus | None) -> str:
    """Bucket of a classified Dropi status: delivered | returned | in_flight | cancelled | other."""
    if status == OrderStatus.DELIVERED:
        return "delivered"
    if status in (OrderStatus.RETURNED, OrderStatus.RETURNING):
        return "returned"
    if status == OrderStatus.CANCELLED:
        return "cancelled"
    if status in (OrderStatus.DISPATCHED, OrderStatus.IN_TRANSIT, OrderStatus.AT_OFFICE,
                  OrderStatus.INCIDENT, OrderStatus.AWAITING_GUIDE, OrderStatus.CONFIRMED):
        return "in_flight"
    return "other"


def confidence(closed: int) -> str:
    """alta >= 30 closed orders, media 10-29, baja < 10."""
    return "alta" if closed >= 30 else "media" if closed >= 10 else "baja"


def _pct(num: float, den: float) -> float | None:
    return None if not den else round(num / den * 100, 1)


def carrier_metrics(rows: list[Outcome]) -> dict:
    """The metrics of one carrier's outcomes (without p, score and verdict)."""
    delivered = sum(r.bucket == "delivered" for r in rows)
    returned = sum(r.bucket == "returned" for r in rows)
    in_flight = sum(r.bucket == "in_flight" for r in rows)
    shipped_rows = [r for r in rows if r.bucket in ("delivered", "returned", "in_flight")]
    shipped = len(shipped_rows)
    closed = delivered + returned
    novelty = [r for r in shipped_rows if r.had_novelty]
    novelty_closed = [r for r in novelty if r.bucket in CLOSED]
    days = [(r.closed_at - r.created_at).total_seconds() / 86400 for r in rows
            if r.bucket == "delivered" and r.closed_at is not None]
    freights = [r.freight for r in shipped_rows if r.freight is not None]
    return {
        "sample": closed, "shipped": shipped, "delivered": delivered, "returned": returned,
        "in_flight": in_flight, "confidence": confidence(closed),
        "effectiveness": _pct(delivered, closed),
        "return_rate": _pct(returned, closed),
        "novelty_rate": _pct(len(novelty), shipped),
        "novelty_recovery": _pct(sum(r.bucket == "delivered" for r in novelty_closed),
                                 len(novelty_closed)),
        "office_rate": _pct(sum(r.went_to_office for r in shipped_rows), shipped),
        "avg_days_to_deliver": round(sum(days) / len(days), 1) if days else None,
        "avg_freight": round(sum(freights) / len(freights)) if freights else None,
        "cost_per_delivery": round(sum(freights) / delivered) if freights and delivered else None,
    }


def verdict(m: dict, p_pct: float, first: bool, many: bool) -> str:
    """One Spanish line about a carrier."""
    if m["confidence"] == "baja":
        return "Pocos envíos cerrados: todavía no se puede juzgar"
    if (m["novelty_rate"] or 0) >= 30:
        return "Muchas novedades: úsala solo si es la única"
    if p_pct < 60:
        return "Devuelve mucho: evítala si hay otra"
    if first and many:
        return "La que más entrega en tu tienda"
    return "Entrega bien" if p_pct >= 80 else "Rendimiento normal"


def compute_scores_report(rows: list[Outcome], settings: Settings) -> dict:
    """ranking + by_department of the outcomes (the data part of GET /api/carriers)."""
    prior = settings.default_delivery_probability / 100
    k = max(float(settings.carrier_prior_strength), 0.0)
    scores = build_scores(rows)
    by_carrier: dict[str, list[Outcome]] = defaultdict(list)
    for r in rows:
        if r.carrier:
            by_carrier[r.carrier].append(r)
    entries = []
    for key, items in by_carrier.items():
        m = carrier_metrics(items)
        p = smoothed(scores, key, "", "", prior, k).p * 100
        entries.append({"carrier": key, "score": round(p, 1), "p": round(p, 1), **m})
    entries.sort(key=lambda e: (-e["p"], -e["sample"], e["carrier"]))
    for i, e in enumerate(entries):
        e["verdict"] = verdict(e, e["p"], i == 0, len(entries) > 1)
    departments: dict[str, list[str]] = defaultdict(list)
    for (carrier, dept) in scores.department:
        departments[dept].append(carrier)
    by_department = []
    for dept, carriers in departments.items():
        items = []
        for carrier in carriers:
            tally = scores.department[(carrier, dept)]
            p = smoothed(scores, carrier, "", dept, prior, k).p * 100
            items.append({
                "carrier": carrier, "p": round(p, 1), "sample": tally.closed,
                "delivered": tally.delivered, "returned": tally.closed - tally.delivered,
                "confidence": confidence(tally.closed),
            })
        items.sort(key=lambda c: (-c["p"], -c["sample"], c["carrier"]))
        by_department.append({
            "department": place_label(dept), "best": items[0]["carrier"] if items else None,
            "carriers": items, "_n": sum(c["sample"] for c in items),
        })
    by_department.sort(key=lambda d: (-d["_n"], d["department"]))
    for d in by_department:
        d.pop("_n")
    return {"ranking": entries, "by_department": by_department}


# --- reading the table ----------------------------------------------------------------------


async def load_outcomes(session: AsyncSession, since: datetime) -> list[Outcome]:
    rows = (await session.execute(
        select(CarrierOutcome).where(CarrierOutcome.created_at >= since)
    )).scalars()
    return [to_outcome(r) for r in rows]


async def load_scores(session: AsyncSession, now: datetime | None = None,
                      days: int = SCORE_DAYS) -> CarrierScores:
    now = now or datetime.now(UTC)
    return build_scores(await load_outcomes(session, now - timedelta(days=days)))


_cache: tuple[float, CarrierScores | None] | None = None


def reset_cache() -> None:
    global _cache
    _cache = None


async def cached_scores(settings: Settings | None = None) -> CarrierScores | None:
    """Scores for the choice, cached per process for 10 minutes. None when there is no history
    or it cannot be read (the choice then behaves as before: the cheapest carrier)."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    import app.db as db

    try:
        async with db.SessionLocal() as session:
            scores = await load_scores(session)
    except Exception as exc:  # noqa: BLE001 - no table / database down: choose as before
        log.debug("carrier scores unavailable: %s", exc)
        return None
    if scores.empty:  # not cached: the first history sync must count at once
        return None
    _cache = (now, scores)
    return scores


async def compute_report(session: AsyncSession, settings: Settings, days: int = SCORE_DAYS,
                         now: datetime | None = None) -> dict:
    """The GET /api/carriers payload (shape documented in app/api/carriers.py)."""
    now = now or datetime.now(UTC)
    rows = await load_outcomes(session, now - timedelta(days=days))
    marker = await session.get(Setting, SYNCED_KEY)
    notes = list(NOTES)
    if not rows:
        notes.insert(0, "Aún no hay historial de transportadoras: pulsa «Actualizar» para "
                        "leerlo de Dropi.")
    return {
        "days": days, "policy": policy_of(settings),
        "prior": float(settings.default_delivery_probability),
        "synced_at": (marker.value or {}).get("at") if marker else None,
        "notes": notes, **compute_scores_report(rows, settings),
    }


# --- the sync ---------------------------------------------------------------------------------


def parse_moment(value: Any) -> datetime | None:
    """Dropi dates ("2026-12-01 10:30:00", ISO) as aware datetimes (naive = Bogotá time)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            moment = datetime.combine(date.fromisoformat(text[:10]), datetime.min.time())
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=BOGOTA)


def _row_department(row: dict) -> str:
    for key in ("department", "department_name", "state", "state_name"):
        if row.get(key):
            return normalize_place(row[key])
    return ""


def _event_moment(event: Any) -> datetime | None:
    return _aware(event.created_at) if getattr(event, "created_at", None) else None


def tuyos_facts(order: Order) -> dict:
    """What our own order knows: novelty, office, freight and when it closed (events loaded)."""
    novelty = order.status == OrderStatus.INCIDENT
    office = order.status == OrderStatus.AT_OFFICE
    closed_at = None
    freight = None
    for event in order.events:
        data = event.data or {}
        if event.type == "status_changed":
            to = data.get("to")
            novelty = novelty or to == OrderStatus.INCIDENT.value
            office = office or to == OrderStatus.AT_OFFICE.value
            if to in (OrderStatus.DELIVERED.value, OrderStatus.RETURNED.value,
                      OrderStatus.RETURNING.value):
                closed_at = _event_moment(event)
        elif event.type == "risk_assessed":
            value = data.get("freight") or (data.get("profit") or {}).get("freight")
            freight = round(value) if value else freight
        elif event.type == "carrier_selected" and data.get("cost"):
            freight = round(data["cost"])
    return {"had_novelty": novelty, "went_to_office": office, "freight": freight,
            "closed_at": closed_at}


async def _chunks(session: AsyncSession, query_for: Any, ids: list[str]) -> list[Any]:
    found: list[Any] = []
    for i in range(0, len(ids), CHUNK):
        found.extend((await session.execute(query_for(ids[i:i + CHUNK]))).scalars().unique())
    return found


def _tuyos_bucket(status: OrderStatus) -> str | None:
    """Bucket of our own order status; None = it never shipped (not an outcome)."""
    bucket = bucket_of_status(status)
    if bucket == "in_flight" and status in (OrderStatus.CONFIRMED,):
        return None
    return None if bucket in ("other", "cancelled") else bucket


async def sync_history(session: AsyncSession, dropi: Any, settings: Settings,
                       now: datetime | None = None) -> int:
    """Copy Dropi's order history into `carrier_outcomes`. Returns the rows written.

    First run (no rows or no marker): the last 180 days; after that the last 30 days. Dropi is
    read only through the MCP (`order_history`, windows of at most 90 days, paginated). Rows are
    upserted by Dropi order id, so running twice changes nothing. A TuyOS order with the same
    Dropi id fills department, novelty, office and freight; otherwise the department comes from
    another order of the same city, and novelty/office from the statuses seen over the syncs
    (a flag, once seen, stays). Our own shipped orders Dropi did not list are added with source
    "tuyos". Raises DropiError (nothing is written) when Dropi fails.
    """
    now = now or datetime.now(UTC)
    today = today_bogota(now)
    marker = await session.get(Setting, SYNCED_KEY)
    have = (await session.execute(select(func.count()).select_from(CarrierOutcome))).scalar() or 0
    days = BACKFILL_DAYS if (marker is None or not have) else DAILY_DAYS
    since = today - timedelta(days=days)
    listed = await dropi.order_history(since, today + timedelta(days=1))

    ids = sorted({str(r["order_id"]) for r in listed if r.get("order_id") is not None})
    orders = {o.dropi_order_id: o for o in await _chunks(
        session, lambda part: select(Order).where(Order.dropi_order_id.in_(part))
        .options(selectinload(Order.events)), ids)}
    existing = {r.dropi_order_id: r for r in await _chunks(
        session, lambda part: select(CarrierOutcome).where(
            CarrierOutcome.dropi_order_id.in_(part)), ids)}
    city_dept: dict[str, str] = {}
    for city, dept in (await session.execute(
            select(Order.city, Order.department).where(Order.department != "").distinct())):
        if normalize_place(city) and normalize_place(dept):
            city_dept.setdefault(normalize_place(city), normalize_place(dept))

    written = 0
    seen: set[str] = set()
    for item in listed:
        dropi_id = str(item.get("order_id") or "").strip()
        if not dropi_id or dropi_id in seen:
            continue
        seen.add(dropi_id)
        order = orders.get(dropi_id)
        carrier = normalize_carrier(
            item.get("shipping_company") or (order.carrier if order else ""))
        if not carrier:
            continue  # no carrier yet (the guide is not generated): not an outcome
        text = str(item.get("status") or "")
        status = classify(text)
        facts = tuyos_facts(order) if order else {}
        city = normalize_place(item.get("city") or (order.city if order else ""))
        dept = (normalize_place(order.department) if order and order.department else "") \
            or _row_department(item) or city_dept.get(city, "")
        created = parse_moment(item.get("created_at")) or (
            _aware(order.created_at) if order else now)
        bucket = bucket_of_status(status)
        old = existing.get(dropi_id)
        seen_novelty = normalize(text) in ("NOVEDAD", "INTENTO DE ENTREGA") \
            or status == OrderStatus.INCIDENT
        seen_office = status == OrderStatus.AT_OFFICE
        closed_at = None
        if bucket in CLOSED:
            closed_at = facts.get("closed_at") or (old.closed_at if old and old.closed_at else None)
            if closed_at is None:
                if old is not None and old.status_bucket not in CLOSED:
                    closed_at = now  # we saw it in flight and now it closed
                else:
                    closed_at = parse_moment(item.get("updated_at"))  # None when unknown
        values = {
            "carrier": carrier, "city": city, "department": dept or None,
            "status_bucket": bucket, "dropi_status": normalize(text)[:64],
            "created_at": created, "closed_at": closed_at,
            "had_novelty": bool(facts.get("had_novelty") or seen_novelty
                                or (old.had_novelty if old else False)),
            "went_to_office": bool(facts.get("went_to_office") or seen_office
                                   or (old.went_to_office if old else False)),
            "freight": facts.get("freight") or (old.freight if old else None),
            "source": "tuyos" if order else "dropi", "updated_at": now,
        }
        written += _upsert(session, old, dropi_id, values)
    written += await _sync_own_orders(session, since, seen, now, city_dept)
    stamp = {"at": now.isoformat()}
    if marker is None:
        session.add(Setting(key=SYNCED_KEY, value=stamp))
    else:
        marker.value = stamp
    await session.commit()
    return written


def _upsert(session: AsyncSession, old: CarrierOutcome | None, dropi_id: str,
            values: dict) -> int:
    if old is None:
        session.add(CarrierOutcome(dropi_order_id=dropi_id, **values))
        return 1
    for name, value in values.items():
        setattr(old, name, value)
    return 1


async def _sync_own_orders(session: AsyncSession, since: date, seen: set[str], now: datetime,
                           city_dept: dict[str, str]) -> int:
    """Our shipped orders that Dropi's list did not return (older than the window, say)."""
    start = datetime.combine(since, datetime.min.time(), tzinfo=BOGOTA)
    orders = (await session.execute(
        select(Order).where(
            Order.dropi_order_id.is_not(None), Order.carrier.is_not(None),
            Order.is_test.is_(False), Order.created_at >= start,
        ).options(selectinload(Order.events))
    )).scalars().all()
    todo = [o for o in orders if o.dropi_order_id not in seen and normalize_carrier(o.carrier)]
    if not todo:
        return 0
    old_rows = {r.dropi_order_id: r for r in await _chunks(
        session, lambda part: select(CarrierOutcome).where(
            CarrierOutcome.dropi_order_id.in_(part)), [o.dropi_order_id for o in todo])}
    written = 0
    for order in todo:
        bucket = _tuyos_bucket(order.status)
        if bucket is None:
            continue
        facts = tuyos_facts(order)
        old = old_rows.get(order.dropi_order_id)
        city = normalize_place(order.city)
        dept = normalize_place(order.department) or city_dept.get(city, "")
        closed_at = facts["closed_at"] if bucket in CLOSED else None
        if bucket in CLOSED and closed_at is None:
            closed_at = old.closed_at if old and old.closed_at else _aware(order.updated_at)
        values = {
            "carrier": normalize_carrier(order.carrier), "city": city, "department": dept or None,
            "status_bucket": bucket, "dropi_status": normalize(order.dropi_status)[:64],
            "created_at": _aware(order.created_at), "closed_at": closed_at,
            "had_novelty": bool(facts["had_novelty"] or (old.had_novelty if old else False)),
            "went_to_office": bool(facts["went_to_office"]
                                   or (old.went_to_office if old else False)),
            "freight": facts["freight"] or (old.freight if old else None),
            "source": old.source if old else "tuyos", "updated_at": now,
        }
        written += _upsert(session, old, str(order.dropi_order_id), values)
    return written


def known_goods_cost(products: list[dict], settings: Settings) -> float | None:
    """Product cost from DROPI_PRODUCT_COST only (no network); None if any product is unknown."""
    costs = settings.product_cost_map
    try:
        if any(int(p["id"]) not in costs for p in products):
            return None
        return sum(costs[int(p["id"])] * int(p["quantity"]) for p in products)
    except (KeyError, TypeError, ValueError):
        return None
