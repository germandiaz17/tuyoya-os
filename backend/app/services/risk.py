"""Rules that need Dropi data, checked before asking the customer to confirm.

R4: if the order came back, the loss (freight x factor) must not exceed MAX_RETURN_LOSS.
    Uses the cheapest carrier that covers the destination; no coverage also blocks the order.
    Exception: an office pickup ("Reclama en oficina Interrapidísimo") ships with the carrier
    the address names, because only that carrier is known to have an office; an office pickup
    that names none waits for the owner to say which one.
R3: the buyer's return probability (Dropi fingerprint) must be below MAX_RETURN_PROBABILITY.
    Buyers without history pass: "no data" is not "bad buyer".
Invariants:
- A failed quote is not "no coverage": R4 is skipped with a warning ("R4 sin verificar").
- A failed fingerprint lookup is not "no history": R3 is skipped with a warning ("R3 sin
  verificar") and `fingerprint_error` in the data. Neither warning blocks by itself.
- Blocked orders go to human review (exception); nothing is cancelled automatically.
On failure: DropiError from Dropi is caught here and turned into a warning.
Tests: tests/test_risk_dispatch.py
"""

import re
import unicodedata
from dataclasses import dataclass, field

from app.config import Settings
from app.models import Order
from app.services.conversations import format_cop
from app.services.dropi import DropiClient
from app.services.dropi_errors import DropiError, safe_error
from app.services.validation import is_office_pickup


@dataclass(slots=True)
class RiskVerdict:
    ok: bool
    reason: str = ""
    data: dict = field(default_factory=dict)
    warning: str = ""  # a rule could not be checked; the order goes on (never blocks by itself)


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


async def assess(order: Order, dropi: DropiClient, settings: Settings) -> RiskVerdict:
    """Run R4 then R3 for an order and return a RiskVerdict.

    Skips everything when Dropi is not configured. Tool failures become `warning`, never a block;
    the freight data (carrier, carrier_id, freight) is returned for the dispatch step.
    """
    if not dropi.configured:
        return RiskVerdict(ok=True, data={"skipped": "dropi no configurado"})

    products = dropi_products(order, settings)
    if products is None:
        return RiskVerdict(ok=False, reason="producto sin equivalente en Dropi")

    warning = ""
    data: dict = {}
    try:
        quotes: list | None = list(
            await dropi.quote_shipping(order.city, order.department, products)
        )
    except DropiError as exc:
        # An MCP failure is not "no coverage": skip R4, keep R3 and leave a visible warning.
        detail = getattr(exc, "detail", "") or str(exc)
        quotes = None
        warning = f"R4 sin verificar: Dropi falló al cotizar ({safe_error(detail, 200)})"
        data = {"quote_error": safe_error(detail, 500)}
    if quotes is not None:
        if not quotes:
            return RiskVerdict(ok=False, reason="R4: ninguna transportadora cubre el destino")
        cheapest = min(quotes, key=lambda q: q.cost)
        chosen = cheapest
        office = is_office_pickup(order.address1, order.address2 or "")
        if office:
            named = named_carrier(f"{order.address1} {order.address2 or ''}", quotes)
            chosen = named or cheapest
        loss = chosen.cost * settings.return_loss_factor
        data = {
            "carrier": chosen.carrier,
            "carrier_id": chosen.carrier_id,
            "freight": chosen.cost,
            "loss_if_returned": loss,
        }
        if office:
            data["office_pickup"] = True
        if office and named is None:
            options = ", ".join(sorted({str(q.carrier) for q in quotes}))
            return RiskVerdict(
                ok=False,
                reason=(
                    "recogida en oficina sin transportadora: indica cuál tiene oficina "
                    f"en el destino (cotizadas: {options})"
                ),
                data=data,
            )
        if loss > settings.max_return_loss:
            return RiskVerdict(
                ok=False,
                reason=(
                    f"R4: si se devuelve cuesta {format_cop(loss)} "
                    f"(máximo {format_cop(settings.max_return_loss)})"
                ),
                data=data,
            )

    try:
        fingerprint = await dropi.fingerprint(_national(order.phone))
    except DropiError as exc:
        # A failed lookup is not "no history": leave a visible warning instead of skipping R3.
        detail = getattr(exc, "detail", "") or str(exc)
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
                reason=(
                    f"R3: comprador con {fingerprint.return_probability}% de devoluciones "
                    f"({fingerprint.risk_label})"
                ),
                data=data,
                warning=warning,
            )
    return RiskVerdict(ok=True, data=data, warning=warning)
