"""Deterministic reading of a customer's reply when the AI assistant is down (pure, no I/O).

Why: inbound WhatsApp replies are normally read by the LLM assistant. When it has no credit or
fails, an order waiting for data stays stuck even though the customer already sent it. This
covers the two common cases without a model: the missing address/barrio and the missing surname.
Rules:
- Address: the text must look like one (a digit or an address keyword, 2+ words, <= 200 chars).
  Candidates are tried in order and the first that leaves no address/barrio missing wins:
  (a) text appended to address2, (b) text as address1 keeping address2, (c) text as address1
  with address2 emptied. If none passes, nothing changes.
- Surname: only when the surname is the single missing field; 1-3 alphabetic words, <= 40 chars,
  not a courtesy phrase ("ok gracias"). It is appended to customer_name.
Invariants:
- No I/O and no clock; the order is never mutated, the caller applies `FallbackResult.changes`.
- A reply that is not clearly the missing data returns None (change nothing).
Tests: tests/test_reply_fallback.py
"""

from dataclasses import dataclass, field

from app.config import Settings
from app.services.validation import (
    BLOCK_WORDS,
    COMPLEX_UNIT_WORDS,
    COMPLEX_WORDS,
    HOUSE_WORDS,
    NEIGHBORHOOD_WORDS,
    RURAL_WORDS,
    STREET_TYPES,
    UNIT_WORDS,
    OrderFacts,
    fold,
    missing_fields,
    words,
)

ADDRESS_FIELDS = ("dirección completa", "barrio")
SURNAME_FIELD = "apellido"
MAX_ADDRESS_LENGTH = 200
MAX_SURNAME_LENGTH = 40
MAX_SURNAME_WORDS = 3
ADDRESS_KEYWORDS = (
    STREET_TYPES | BLOCK_WORDS | HOUSE_WORDS | RURAL_WORDS | NEIGHBORHOOD_WORDS | UNIT_WORDS
    | COMPLEX_WORDS | COMPLEX_UNIT_WORDS
)
# Replies that are not a surname even when they are one to three letters-only words.
NOT_A_NAME = {
    "ok", "okay", "oka", "si", "no", "gracias", "hola", "buenas", "buenos", "buen", "dia",
    "dias", "tardes", "noches", "listo", "vale", "bueno", "claro", "dale", "perfecto", "por",
    "favor", "porfa", "confirmo", "confirmado", "mil", "muchas", "ya", "bien", "entendido",
    "que", "cual", "como", "donde", "cuando", "pedido", "mi", "el", "la",
}


@dataclass(slots=True)
class FallbackResult:
    """Order columns to change (`column -> new value`) and which kind of reply it was."""

    kind: str  # "address" | "surname"
    changes: dict[str, str] = field(default_factory=dict)


def looks_like_address(text: str) -> bool:
    """A digit or an address keyword, at least two words, not absurdly long."""
    clean = text.strip()
    if len(clean) > MAX_ADDRESS_LENGTH or len(clean.split()) < 2:
        return False
    return any(c.isdigit() for c in clean) or any(t in ADDRESS_KEYWORDS for t in words(clean))


def looks_like_surname(text: str) -> bool:
    """One to three alphabetic words, short, and not a courtesy phrase."""
    clean = text.strip()
    parts = clean.split()
    if not parts or len(parts) > MAX_SURNAME_WORDS or len(clean) > MAX_SURNAME_LENGTH:
        return False
    if not all(p.replace("'", "").replace("-", "").isalpha() for p in parts):
        return False
    return not any(fold(p) in NOT_A_NAME for p in parts)


def _facts(order, **override) -> OrderFacts:
    base = {
        "customer_name": order.customer_name or "",
        "phone": order.phone,
        "department": order.department or "",
        "city": order.city or "",
        "address1": order.address1 or "",
        "address2": order.address2 or "",
    }
    base.update(override)
    return OrderFacts(**base)


def _address_candidates(address1: str, address2: str, text: str) -> list[tuple[str, str]]:
    appended = f"{address2}, {text}".strip(", ").strip() if address2.strip() else text
    return [(address1, appended), (text, address2), (text, "")]


def _reply_address(order, text: str, settings: Settings) -> FallbackResult | None:
    if not looks_like_address(text):
        return None
    text = text.strip()
    for address1, address2 in _address_candidates(
        order.address1 or "", (order.address2 or "").strip(), text
    ):
        facts = _facts(order, address1=address1, address2=address2)
        if any(f in ADDRESS_FIELDS for f in missing_fields(facts, settings.require_neighborhood)):
            continue
        changes = {}
        if address1 != (order.address1 or ""):
            changes["address1"] = address1
        if address2 != (order.address2 or ""):
            changes["address2"] = address2
        return FallbackResult("address", changes) if changes else None
    return None


def _reply_surname(order, text: str) -> FallbackResult | None:
    if not looks_like_surname(text):
        return None
    name = f"{(order.customer_name or '').strip()} {text.strip()}".strip()
    return FallbackResult("surname", {"customer_name": name})


def apply_reply(
    order, text: str, missing: list[str], settings: Settings
) -> FallbackResult | None:
    """The change that `text` makes to the order's data, or None when it is not clearly it.

    `order` is anything with the order's customer_name, phone, department, city, address1 and
    address2 attributes; `missing` is what `validation.missing_fields` returned for it.
    """
    if not text or not text.strip():
        return None
    if any(f in ADDRESS_FIELDS for f in missing):
        return _reply_address(order, text, settings)
    if missing == [SURNAME_FIELD]:
        return _reply_surname(order, text)
    return None
