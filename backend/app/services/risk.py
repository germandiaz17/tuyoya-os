"""Rules that need Dropi data, checked before asking the customer to confirm.

R4: if the order came back, the loss (freight x factor) must not exceed MAX_RETURN_LOSS.
    Uses the cheapest carrier that covers the destination; no coverage also blocks the order.
    Exception: an office pickup ("Reclama en oficina Interrapidísimo") ships with the carrier
    the address names, because only that carrier is known to have an office; an office pickup
    that names none waits for the owner to say which one.
R3: the buyer's return probability (Dropi fingerprint) must be below MAX_RETURN_PROBABILITY, and
    the buyer must not return more than it receives. Buyers without history pass: "no data" is
    not "bad buyer".
R7: the expected profit of the order must not be negative (see `_profit`).
Carrier choice: with carrier history (see services/carriers.py) the carrier is the one with the best
    smoothed delivery probability for the destination (CARRIER_POLICY), not the cheapest; the choice
    and its Spanish reason are left in a `carrier_choice` event. Without history: the cheapest.
    The chosen carrier's smoothed p also stands in for DEFAULT_DELIVERY_PROBABILITY in R7 when the
    buyer has no usable Dropi fingerprint.
Traffic light: every verdict carries a `level` (green, yellow, red). Red = not a prospect to ship
    (R3, R4, R6, R7, no coverage); yellow = it needs a human or the assistant (missing data, a
    rule that could not be checked, thin profit); green = nothing to fix.
Invariants:
- A failed quote is not "no coverage": R4 is skipped with a warning ("R4 sin verificar").
- A failed fingerprint lookup is not "no history": R3 is skipped with a warning ("R3 sin
  verificar") and `fingerprint_error` in the data. Neither warning blocks by itself.
- Blocked orders go to human review (exception); nothing is cancelled automatically.
On failure: DropiError from Dropi is caught here and turned into a warning.
Tests: tests/test_risk_dispatch.py, tests/test_carriers.py
"""

import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.config import Settings
from app.models import Order
from app.services import carriers
from app.services.conversations import format_cop
from app.services.dropi import CarrierQuote, DropiClient
from app.services.dropi_errors import DropiAuthError, DropiError, DropiUnavailable, safe_error
from app.services.orders import add_event
from app.services.validation import is_office_pickup


@dataclass(slots=True)
class RiskVerdict:
    ok: bool
    reason: str = ""
    data: dict = field(default_factory=dict)
    warning: str = ""  # a rule could not be checked; the order goes on (never blocks by itself)
    level: str = "green"  # traffic light: green | yellow | red
    note: str = ""  # why a passing order is yellow (it ships, but not on its own)

    def record(self) -> dict:
        """The `risk_assessed` event payload: what the traffic light is computed from."""
        out: dict = {"ok": self.ok, "level": self.level, **self.data}
        for key, value in (("reason", self.reason), ("note", self.note),
                           ("warning", self.warning)):
            if value:
                out[key] = value
        return out


def dropi_products(order: Order, settings: Settings) -> list[dict] | None:
    """Shopify line items -> Dropi products. None if any item has no Dropi equivalent."""
    items = (order.raw or {}).get("line_items") or []
    mapping = settings.product_map
    products = []
    for item in items:
        title = str(item.get("title", "")).lower()
        key, product_id = next(
            ((k, pid) for k, pid in mapping.items() if k in title), (None, None)
        )
        if product_id is None:
            return None
        line = {
            "id": product_id,
            "price": float(item.get("price") or 0),
            "quantity": int(item.get("quantity") or 1),
        }
        # Only products with sizes/colors carry the Dropi variation id in the Shopify SKU;
        # any other product's SKU is just an internal code and must not be sent as a variation.
        sku = str(item.get("sku") or "").strip()
        if key in settings.variable_keys and sku.isdigit() and int(sku) != product_id:
            line["variation_id"] = int(sku)
        products.append(line)
    return _match_total(products, float(order.total or 0)) if products else None


def variation_problem(order: Order, settings: Settings) -> str:
    """Spanish reason when a variable product (polo) line has no usable numeric variation id.

    Without it Dropi would quote and create the order as a simple product (wrong or rejected
    size), so the order must not be quoted or created."""
    for item in (order.raw or {}).get("line_items") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).lower()
        key, product_id = next(
            ((k, pid) for k, pid in settings.product_map.items() if k in title), (None, None)
        )
        if product_id is None or key not in settings.variable_keys:
            continue
        sku = str(item.get("sku") or "").strip()
        if not (sku.isdigit() and int(sku) != product_id):
            name = str(item.get("title") or key)[:60]
            return f"falta la talla/color (variación de Dropi) de «{name}»: revisa el SKU"
    return ""


def _match_total(products: list[dict], total: float) -> list[dict]:
    """Discounts (quantity offers) live outside the line price: spread them so Dropi collects
    exactly what the customer pays."""
    listed = sum(p["price"] * p["quantity"] for p in products)
    if total <= 0 or listed <= 0 or abs(listed - total) < 1:
        return products
    factor = total / listed
    for p in products:
        p["price"] = round(p["price"] * factor)
    return products


def _plain(text: str) -> str:
    """Lower case without accents, so "Interrapidísimo" and "INTERRAPIDISIMO" compare equal."""
    folded = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in folded if not unicodedata.combining(c)).lower()


_CARRIER_ALIASES = {"interrapidisimo": ("interapidisimo", "interrapidismo", "inter rapidisimo")}


def named_carrier(text: str, quotes: list):
    """The quoted carrier that `text` mentions by name (the customer's choice), else None."""
    plain = _plain(text)
    for quote in quotes:
        name = _plain(str(quote.carrier)).strip()
        names = (name, *_CARRIER_ALIASES.get(name, ()))
        if name and any(re.search(rf"\b{re.escape(n)}\b", plain) for n in names):
            return quote
    return None


def _national(phone: str | None) -> str:
    digits = "".join(c for c in (phone or "") if c.isdigit())
    return digits[2:] if digits.startswith("57") and len(digits) > 10 else digits


def _lookup_costs(order_products: list[dict], settings: Settings) -> dict[int, str]:
    """Search word per product id, from the Shopify-title keyword map."""
    by_id = {pid: key for key, pid in settings.product_map.items()}
    return {int(p["id"]): by_id.get(int(p["id"]), "") for p in order_products}


async def product_costs(
    dropi: DropiClient, products: list[dict], settings: Settings
) -> tuple[dict[int, float], str]:
    """Cost per product id: DROPI_PRODUCT_COST first, then Dropi's catalog.

    Returns: (costs, warning). A product with no known cost is left out and named in the warning.
    """
    ids = {int(p["id"]) for p in products}
    costs = {i: c for i, c in settings.product_cost_map.items() if i in ids}
    warning = ""
    missing = ids - set(costs)
    if missing:
        try:
            lookup = await dropi.product_costs(
                {i: w for i, w in _lookup_costs(products, settings).items() if i in missing}
            )
            costs.update(lookup)
        except (DropiError, AttributeError) as exc:
            detail = getattr(exc, "detail", "") or str(exc)
            warning = ("rentabilidad sin verificar: Dropi falló al consultar costos "
                       f"({safe_error(detail, 120)})")
    still = sorted(ids - set(costs))
    if still and not warning:
        warning = "rentabilidad sin verificar: sin costo de producto para " + ", ".join(
            str(i) for i in still)
    return costs, warning


def _profit(
    order: Order, products: list[dict], freight: float, costs: dict[int, float],
    fingerprint, settings: Settings, carrier_p: float | None = None,
) -> dict | None:
    """Expected profit of shipping this order, in COP.

    margin = what the customer pays - product cost - freight (what we keep if it is delivered).
    loss = freight x RETURN_LOSS_FACTOR (what a return costs us).
    The buyer's delivered/returned odds come from the Dropi fingerprint (normalized, because they
    do not add up to 100); a buyer without history gets the chosen carrier's smoothed delivery
    probability (`carrier_p`, a fraction) when there is carrier history, else
    DEFAULT_DELIVERY_PROBABILITY.
    expected = p_delivered x margin - p_returned x loss. None when a product cost is unknown.
    """
    if any(int(p["id"]) not in costs for p in products):
        return None
    goods = sum(costs[int(p["id"])] * int(p["quantity"]) for p in products)
    margin = float(order.total or 0) - goods - freight
    loss = freight * settings.return_loss_factor
    known = bool(fingerprint and fingerprint.has_data)
    if known and fingerprint.delivery_probability + fingerprint.return_probability > 0:
        total = fingerprint.delivery_probability + fingerprint.return_probability
        p_del = fingerprint.delivery_probability / total
    else:
        known = False
        p_del = settings.default_delivery_probability / 100 if carrier_p is None else carrier_p
    expected = p_del * margin - (1 - p_del) * loss
    out = {
        "revenue": round(float(order.total or 0)), "product_cost": round(goods),
        "freight": round(freight), "margin": round(margin), "loss_if_returned": round(loss),
        "p_delivered": round(p_del * 100), "profile_known": known,
        "expected_profit": round(expected),
    }
    if not known and carrier_p is not None:
        out["p_source"] = "transportadora"
    return out


@dataclass(slots=True)
class CarrierPick:
    """The carrier choice for a list of quotes: `chosen` is None when none may be used."""

    chosen: CarrierQuote | None
    cheapest: CarrierQuote
    office: bool = False
    note: str = ""  # why a carrier was substituted (office pickup without a named carrier)
    reason: str = ""  # Spanish reason when `chosen` is None
    ranked: list = field(default_factory=list)  # RankedQuote, best first (only with history)
    choice: dict | None = None  # the `carrier_choice` event payload (only with history)
    chosen_p: float | None = None  # smoothed delivery probability (fraction) of `chosen`


def _pick_cheapest(order: Order, quotes: list[CarrierQuote]) -> CarrierPick:
    """Cheapest quote; an office pickup uses the carrier the address names, else the cheapest
    with its own branch (`CarrierQuote.direct`), else none."""
    cheapest = min(quotes, key=lambda q: q.cost)
    office = is_office_pickup(order.address1, order.address2 or "")
    if not office:
        return CarrierPick(cheapest, cheapest)
    named = named_carrier(f"{order.address1} {order.address2 or ''}", quotes)
    if named:
        return CarrierPick(named, cheapest, office=True)
    direct = [q for q in quotes if q.direct]
    if direct:
        chosen = min(direct, key=lambda q: q.cost)
        note = (f"recogida en oficina sin transportadora: se usa {chosen.carrier}, "
                "la más barata con sede propia en el destino")
        return CarrierPick(chosen, cheapest, office=True, note=note)
    options = ", ".join(sorted({str(q.carrier) for q in quotes}))
    reason = ("recogida en oficina sin transportadora: ninguna tiene sede propia "
              f"en el destino (cotizadas: {options})")
    return CarrierPick(None, cheapest, office=True, reason=reason)


def pick_carrier(
    order: Order, quotes: list[CarrierQuote], scores: "carriers.CarrierScores | None" = None,
    settings: Settings | None = None, goods_cost: float | None = None,
) -> CarrierPick:
    """The carrier for an order. `quotes` must not be empty.

    Without `scores` (no history, or the feature off) or `settings`: the cheapest quote, exactly as
    before. With them: the policy of `carriers.rank_quotes` (CARRIER_POLICY). Office pickup rules
    come first in both cases: the carrier the address names, else only quotes with their own
    branch (`CarrierQuote.direct`), else none.
    """
    if scores is None or settings is None:
        return _pick_cheapest(order, quotes)
    cheapest = min(quotes, key=lambda q: q.cost)
    ranked = carriers.rank_quotes(order, quotes, scores, settings, goods_cost)
    office = is_office_pickup(order.address1, order.address2 or "")
    note, why = "", ""
    chosen_rank = ranked[0]
    if office:
        named = named_carrier(f"{order.address1} {order.address2 or ''}", quotes)
        if named:
            chosen_rank = next(r for r in ranked if r.quote is named)
            why = "la que nombra la dirección (recogida en oficina)"
        else:
            direct = [q for q in quotes if q.direct]
            if not direct:
                options = ", ".join(sorted({str(q.carrier) for q in quotes}))
                reason = ("recogida en oficina sin transportadora: ninguna tiene sede propia "
                          f"en el destino (cotizadas: {options})")
                return CarrierPick(None, cheapest, office=True, reason=reason)
            best = carriers.rank_quotes(order, direct, scores, settings, goods_cost)[0]
            chosen_rank = next(r for r in ranked if r.quote is best.quote)
            how = ("la más barata" if carriers.policy_of(settings) == "barata"
                   else "la de mejor entrega")
            note = (f"recogida en oficina sin transportadora: se usa {chosen_rank.carrier}, "
                    f"{how} con sede propia en el destino")
            why = f"{how} con sede propia en el destino (recogida en oficina)"
    carriers.finalize(ranked, chosen_rank, order, settings, why)
    return CarrierPick(
        chosen_rank.quote, cheapest, office=office, note=note, ranked=ranked,
        choice=carriers.choice_record(order, ranked, chosen_rank, cheapest, settings),
        chosen_p=None if chosen_rank.level == "previo" else chosen_rank.p,
    )


def _record_choice(order: Order, pick: CarrierPick, source: str) -> None:
    """Leave a `carrier_choice` event (policy, chosen, cheapest, p of each quote, Spanish reason).
    The same choice as the last one is not recorded again."""
    if pick.choice is None:
        return
    last = next((e for e in reversed(order.events) if e.type == "carrier_choice"), None)
    if last is not None and last.data == pick.choice:
        return
    add_event(order, "carrier_choice", source, pick.choice)


async def choose_carrier(
    order: Order, dropi: DropiClient, settings: Settings
) -> tuple[CarrierQuote | None, str]:
    """Quote Dropi and choose the carrier for an order (never leave the choice to Dropi).

    Returns: (quote, "") or (None, Spanish reason). Dropi refusing the quote is a reason too.
    Raises: DropiUnavailable / DropiAuthError (transient: the caller retries next minute).
    """
    products = dropi_products(order, settings)
    if products is None:
        return None, "producto sin equivalente en Dropi"
    if problem := variation_problem(order, settings):
        return None, problem
    args = {"city": order.city, "department": order.department,
            "products": [p["id"] for p in products]}
    started = time.monotonic()
    try:
        quotes = list(await dropi.quote_shipping(order.city, order.department, products))
    except DropiError as exc:
        detail = getattr(exc, "detail", "") or str(exc)
        _trace(order, "quote_shipping", args, f"error: {exc}", started, error=detail,
               source="dispatch")
        if isinstance(exc, (DropiUnavailable, DropiAuthError)):
            raise
        return None, f"Dropi falló al cotizar ({safe_error(detail, 200)})"
    if not quotes:
        _trace(order, "quote_shipping", args, "0 transportadoras", started, source="dispatch")
        return None, "ninguna transportadora cubre el destino"
    scores = await carriers.cached_scores(settings)
    pick = pick_carrier(order, quotes, scores, settings,
                        carriers.known_goods_cost(products, settings))
    _trace(order, "quote_shipping", args, _pick_summary(order, pick), started, source="dispatch")
    _record_choice(order, pick, "dispatch")
    return pick.chosen, pick.reason


TRACE_DEDUPE_WINDOW = timedelta(hours=1)


def _repeats_last_trace(order: Order, data: dict) -> bool:
    """True when the order's last `tool_call` of this tool is identical and under an hour old,
    so repeated assessments or dispatch retries do not pile up the same event."""
    last = next((e for e in reversed(order.events)
                 if e.type == "tool_call" and (e.data or {}).get("tool") == data["tool"]), None)
    if last is None:
        return False
    same = all((last.data or {}).get(k) == data.get(k) for k in ("args", "summary", "ok"))
    at = last.created_at or datetime.now(UTC)  # not flushed yet: it was just added
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return same and datetime.now(UTC) - at < TRACE_DEDUPE_WINDOW


def _trace(order: Order, tool: str, args: dict, summary: str, started: float,
           error: str | None = None, source: str = "risk") -> None:
    """Leave a `tool_call` event for a Dropi lookup of the risk assessment or the carrier choice
    at dispatch (same shape as the worker's), so the order's MCP history shows the quote and the
    fingerprint too. An identical call within the last hour is not recorded again."""
    data: dict = {"server": "dropi", "tool": tool, "args": args, "summary": summary[:140],
                  "ok": error is None, "ms": int((time.monotonic() - started) * 1000)}
    if error is not None:
        data["error"] = safe_error(error, 500)
    if _repeats_last_trace(order, data):
        return
    add_event(order, "tool_call", source, data)


def _pick_summary(order: Order, pick: CarrierPick) -> str:
    """"ENVIA $16.257 (más barata con sede propia)": what was chosen and why."""
    if pick.chosen is None:
        return pick.reason or "ninguna transportadora utilizable"
    if pick.choice is not None:
        return f"{pick.chosen.carrier} {format_cop(pick.chosen.cost)} ({pick.choice['reason']})"
    if pick.office and named_carrier(f"{order.address1} {order.address2 or ''}", [pick.chosen]):
        why = "la nombrada en la dirección"
    elif pick.note:
        why = "más barata con sede propia"
    else:
        why = "más barata"
    return f"{pick.chosen.carrier} {format_cop(pick.chosen.cost)} ({why})"


def city_note(order: Order) -> str:
    return (f"Dropi no reconoce la ciudad '{order.city}' en {order.department}: "
            "pide el municipio")


async def assess(order: Order, dropi: DropiClient, settings: Settings) -> RiskVerdict:
    """Run R4, R6, R3 and R7 for an order and return a RiskVerdict (with its traffic-light level).

    Skips everything when Dropi is not configured. Tool failures become `warning` (yellow), never
    a block; the freight data (carrier, carrier_id, freight) and the profit figures are returned
    for the dispatch step and the panel.
    """
    if not dropi.configured:
        return RiskVerdict(ok=True, data={"skipped": "dropi no configurado"})

    products = dropi_products(order, settings)
    if products is None:
        return RiskVerdict(ok=False, level="yellow", reason="producto sin equivalente en Dropi")
    if problem := variation_problem(order, settings):
        return RiskVerdict(ok=False, level="yellow", reason=problem)

    warning = ""
    data: dict = {}
    chosen = None
    carrier_p: float | None = None
    quote_args = {"city": order.city, "department": order.department,
                  "products": [p["id"] for p in products]}
    started = time.monotonic()
    try:
        quotes: list | None = await dropi.quote_shipping(order.city, order.department, products)
        _trace(order, "quote_shipping", quote_args, f"{len(quotes)} transportadoras", started)
    except DropiError as exc:
        # An MCP failure is not "no coverage": skip R4, keep R3 and leave a visible warning.
        detail = getattr(exc, "detail", "") or str(exc)
        _trace(order, "quote_shipping", quote_args, f"error: {exc}", started, error=detail)
        quotes = None
        warning = f"R4 sin verificar: Dropi falló al cotizar ({safe_error(detail, 200)})"
        data = {"quote_error": safe_error(detail, 500)}
    if quotes is not None:
        if not quotes and getattr(quotes, "city_found", True) is False:
            # Dropi has no city by this name: not "no coverage". The worker asks the customer.
            return RiskVerdict(
                ok=False, level="yellow", reason=city_note(order),
                data={"city_unrecognized": True, "city": order.city,
                      "department": order.department},
            )
        if not quotes:
            return RiskVerdict(ok=False, level="red",
                               reason="R4: ninguna transportadora cubre el destino")
        scores = await carriers.cached_scores(settings)
        pick = pick_carrier(order, quotes, scores, settings,
                            carriers.known_goods_cost(products, settings))
        _record_choice(order, pick, "risk")
        carrier_p = pick.chosen_p
        cheapest, chosen, office, office_note = pick.cheapest, pick.chosen, pick.office, pick.note
        data = {"quotes": [{"carrier": q.carrier, "cost": round(q.cost),
                            "direct": q.direct} for q in quotes]}
        if office:
            data["office_pickup"] = True
        dropi_city = getattr(quotes, "dropi_city", "")
        if dropi_city and _plain(dropi_city) != _plain(order.city):
            data["dropi_city"] = dropi_city  # Dropi's spelling ("Bogota D.C." -> "BOGOTA")
        if chosen is None:
            data.update({"carrier": cheapest.carrier, "carrier_id": cheapest.carrier_id,
                         "freight": cheapest.cost})
            return RiskVerdict(ok=False, level="yellow", reason=pick.reason, data=data)
        loss = chosen.cost * settings.return_loss_factor
        data.update({
            "carrier": chosen.carrier,
            "carrier_id": chosen.carrier_id,
            "freight": chosen.cost,
            "loss_if_returned": loss,
        })
        if loss > settings.max_return_loss:
            return RiskVerdict(
                ok=False,
                level="red",
                reason=(
                    f"R4: si se devuelve cuesta {format_cop(loss)} "
                    f"(máximo {format_cop(settings.max_return_loss)})"
                ),
                data=data,
            )
    else:
        office_note = ""

    fp_args = {"phone": (_national(order.phone) or "")[-4:]}
    started = time.monotonic()
    try:
        fingerprint = await dropi.fingerprint(_national(order.phone))
        _trace(order, "get_customer_fingerprint_profile", fp_args,
               "con historial" if fingerprint and fingerprint.has_data else "sin historial",
               started)
    except DropiError as exc:
        # A failed lookup is not "no history": leave a visible warning instead of skipping R3.
        detail = getattr(exc, "detail", "") or str(exc)
        _trace(order, "get_customer_fingerprint_profile", fp_args, f"error: {exc}", started,
               error=detail)
        fingerprint = None
        note = f"R3 sin verificar: Dropi falló al consultar ({safe_error(detail, 200)})"
        warning = f"{warning}; {note}" if warning else note
        data["fingerprint_error"] = safe_error(detail, 500)
    if fingerprint and fingerprint.has_data:
        data["return_probability"] = fingerprint.return_probability
        data["delivery_probability"] = fingerprint.delivery_probability
        freight = data.get("freight") or 0
        if (
            freight > settings.high_freight
            and fingerprint.delivery_probability < settings.high_freight_min_delivery
            and fingerprint.return_probability < settings.max_return_probability
        ):
            return RiskVerdict(
                ok=False,
                level="red",
                reason=(
                    f"R6: flete de {format_cop(freight)} "
                    f"(más de {format_cop(settings.high_freight)}) "
                    f"y el comprador entrega solo {fingerprint.delivery_probability}% "
                    f"({fingerprint.risk_label})"
                ),
                data=data,
            )
        if fingerprint.return_probability >= settings.max_return_probability:
            return RiskVerdict(
                ok=False,
                level="red",
                reason=(
                    f"R3: comprador con {fingerprint.return_probability}% de devoluciones "
                    f"({fingerprint.risk_label})"
                ),
                data=data,
                warning=warning,
            )
        if fingerprint.return_probability > fingerprint.delivery_probability:
            return RiskVerdict(
                ok=False,
                level="red",
                reason=(
                    f"R3: devuelve más de lo que recibe ({fingerprint.return_probability}% "
                    f"devoluciones, {fingerprint.delivery_probability}% entregas)"
                ),
                data=data,
                warning=warning,
            )

    notes = [office_note] if office_note else []
    if chosen is not None:
        costs, cost_warning = await product_costs(dropi, products, settings)
        profit = _profit(order, products, chosen.cost, costs, fingerprint, settings, carrier_p)
        if profit is not None:
            data["profit"] = profit
            if profit["expected_profit"] < 0:
                return RiskVerdict(
                    ok=False,
                    level="red",
                    reason=(
                        f"R7: ganancia esperada negativa ({format_cop(profit['expected_profit'])}; "
                        f"si se entrega deja {format_cop(profit['margin'])})"
                    ),
                    data=data,
                    warning=warning,
                )
            # The expected profit must beat the freight itself: otherwise one return wipes it out.
            if profit["expected_profit"] <= profit["freight"]:
                notes.append(
                    f"ganancia esperada baja ({format_cop(profit['expected_profit'])}, "
                    f"debe superar el flete de {format_cop(profit['freight'])})"
                )
        if cost_warning:
            warning = f"{warning}; {cost_warning}" if warning else cost_warning
    level = "yellow" if (warning or notes) else "green"
    return RiskVerdict(ok=True, level=level, data=data, warning=warning,
                       note="; ".join(notes))
