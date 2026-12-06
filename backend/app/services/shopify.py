"""Shopify webhook helpers: signature check and payload parsing.

Orders come from the Releasit COD form, which also copies the form fields into
`note_attributes` (Nombre completo, Teléfono, Departamento, Ciudad, Dirección, ...).
The shipping address is the primary source; note attributes fill the gaps.
"""

import base64
import hashlib
import hmac
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


def verify_hmac(raw_body: bytes, header_hmac: str | None, secret: str) -> bool:
    if not secret or not header_hmac:
        return False
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, header_hmac)


def normalize_phone(value: str | None, default_country: str = "57") -> str | None:
    """Return an E.164 phone (+57XXXXXXXXXX) or None if it can't be read."""
    if not value:
        return None
    digits = re.sub(r"\D", "", value)
    if len(digits) == 10 and digits.startswith("3"):  # Colombian mobile without country code
        digits = default_country + digits
    if len(digits) < 11 or len(digits) > 15:
        return None
    return "+" + digits


@dataclass(slots=True)
class ParsedOrder:
    shopify_id: int
    shopify_name: str
    customer_name: str
    phone: str | None
    department: str
    city: str
    address1: str
    address2: str
    quantity: int
    total: Decimal
    currency: str
    tags: set[str]


def _note_attributes(payload: dict[str, Any]) -> dict[str, str]:
    attrs = payload.get("note_attributes") or []
    return {str(a.get("name", "")).strip().lower(): str(a.get("value", "")).strip() for a in attrs}


def parse_order(payload: dict[str, Any]) -> ParsedOrder:
    ship = payload.get("shipping_address") or {}
    notes = _note_attributes(payload)
    tags = {t.strip().lower() for t in str(payload.get("tags") or "").split(",") if t.strip()}

    raw_phone = ship.get("phone") or payload.get("phone") or notes.get("teléfono")
    name = (
        notes.get("nombre completo")
        or ship.get("name")
        or " ".join(filter(None, [ship.get("first_name"), ship.get("last_name")]))
    )

    return ParsedOrder(
        shopify_id=int(payload["id"]),
        shopify_name=str(payload.get("name") or f"#{payload.get('order_number', '')}"),
        customer_name=(name or "").strip(" -"),
        phone=normalize_phone(raw_phone),
        department=(ship.get("province") or notes.get("departamento") or "").strip(),
        city=(ship.get("city") or notes.get("ciudad") or "").strip(),
        address1=(ship.get("address1") or notes.get("dirección") or "").strip(),
        address2=(ship.get("address2") or notes.get("barrio, apto o punto de referencia") or "")
        .strip(),
        quantity=sum(int(li.get("quantity") or 0) for li in payload.get("line_items") or []) or 1,
        total=Decimal(str(payload.get("total_price") or "0")),
        currency=str(payload.get("currency") or "COP"),
        tags=tags,
    )
