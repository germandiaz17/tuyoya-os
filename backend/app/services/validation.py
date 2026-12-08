"""Order validation rules (pure functions, no I/O).

Implemented here: R1 (blocked zones), R2 (basic city sanity) and R5 (complete contact and
address data). R3 and R4 need Dropi data and live in risk.py.
Address check (R5), Colombian formats:
- Nomenclature: "Calle 10 # 20-30", "Cra 5 12 30" -> street type plus three numbers.
- Blocks: "Mz 4 casa 12" -> manzana plus casa/lote number.
- Descriptive or rural: "Vereda La Esperanza finca El Roble" -> enough words to find it.
- Residential complex (address1 + address2 together): a complex word, a unit with a number and
  the complex name -> "Arboleda campestre" + "Conjunto Payande torre 19 apto 204".
Urban addresses also need the neighborhood (barrio), unless `require_neighborhood` is off.
Invariants:
- No I/O and no clock: the same facts always give the same result.
- Outcome OK, NEEDS_INFO (ask the customer) or EXCEPTION (a human decides, e.g. blocked zone).
Tests: tests/test_validation.py
"""

import re
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum


class Outcome(StrEnum):
    OK = "ok"
    NEEDS_INFO = "needs_info"  # ask the customer for the missing data
    EXCEPTION = "exception"  # a human decides (e.g. blocked zone)


@dataclass(slots=True)
class OrderFacts:
    customer_name: str
    phone: str | None
    department: str
    city: str
    address1: str
    address2: str = ""
    city_unrecognized: bool = False  # Dropi found no city by this name (see risk.assess)


@dataclass(slots=True)
class ValidationResult:
    outcome: Outcome
    rule: str | None = None
    reason: str = ""
    missing: list[str] = field(default_factory=list)


def fold(text: str) -> str:
    """Lowercase and strip accents so 'San Andrés' matches 'san andres'."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip()


def words(text: str) -> list[str]:
    # Split glued street types and numbers: "Cll65#73a-03" -> cll, 65, 73, a, 03.
    return re.findall(r"[a-z]+|[0-9]+", fold(text))


STREET_TYPES = {
    "calle", "cl", "cll", "clle", "carrera", "cra", "cr", "kr", "kra", "crr", "k", "avenida",
    "av", "avda", "ak", "ac", "diagonal", "dg", "diag", "transversal", "tv", "tr", "trans",
    "transv", "circular", "cq", "autopista", "via",
}
BLOCK_WORDS = {"manzana", "mz", "mza"}
HOUSE_WORDS = {"casa", "cs", "lote", "lt"}
RURAL_WORDS = {
    "vereda", "vda", "finca", "km", "kilometro", "corregimiento", "parcela", "hacienda",
    "caserio", "inspeccion",
}
NEIGHBORHOOD_WORDS = {
    "barrio", "br", "bario", "urbanizacion", "urb", "conjunto", "conj", "ciudadela", "villa",
    "villas", "sector", "condominio", "comuna", "unidad", "residencial", "reparto",
}
# Words that describe the unit, not where it is (an address2 made only of these has no barrio).
UNIT_WORDS = {
    "apto", "apt", "ap", "apartamento", "torre", "t", "interior", "int", "piso", "bloque",
    "bl", "casa", "local", "oficina", "of", "edificio", "edif", "no", "nro", "numero", "n",
    "primer", "segundo", "tercer", "puerta", "porteria",
}
# Pickup at the carrier's office ("Reclama en oficina Interrapidísimo Nemocón").
CARRIER_WORDS = {
    "interrapidisimo", "interapidisimo", "interrapidismo", "servientrega", "coordinadora",
    "deprisa",
}
PICKUP_WORDS = {"reclama", "reclamar", "recoge", "recoger", "oficina"}
# Residential complexes ("Conjunto Payande torre 19 apto 204"): the address is the complex + unit.
COMPLEX_WORDS = {
    "conjunto", "conjuntos", "conj", "condominio", "edificio", "edif", "urbanizacion", "urb",
    "residencial", "unidad", "torres",
}
COMPLEX_UNIT_WORDS = {
    "torre", "t", "bloque", "bl", "interior", "int", "apto", "apt", "ap", "apartamento", "casa",
    "lote",
}
MIN_COMPLEX_NAME_LENGTH = 3
MIN_RURAL_WORDS = 5
MIN_DESCRIPTIVE_ADDRESS_WORDS = 4
MIN_DESCRIPTIVE_WORDS = 6


def is_office_pickup(address1: str, address2: str = "") -> bool:
    """True when the address is a carrier office pickup (no street address needed)."""
    tokens = set(words(f"{address1} {address2}"))
    if tokens & CARRIER_WORDS:
        return True
    return "oficina" in tokens and bool(tokens & (PICKUP_WORDS - {"oficina"}))


def is_complex_address(address1: str, address2: str = "") -> bool:
    """True for a residential complex: complex word + unit with a number + a complex name.

    Looks at address1 and address2 together, because customers split them anywhere.
    """
    tokens = words(f"{address1} {address2}")
    if not any(t in COMPLEX_WORDS for t in tokens):
        return False
    has_unit = any(
        t in COMPLEX_UNIT_WORDS and nxt.isdigit()
        for t, nxt in zip(tokens, tokens[1:], strict=False)
    )
    if not has_unit:
        return False
    reserved = COMPLEX_WORDS | COMPLEX_UNIT_WORDS | UNIT_WORDS | STREET_TYPES
    return any(
        len(t) >= MIN_COMPLEX_NAME_LENGTH and t not in reserved and not t.isdigit()
        for t in tokens
    )


def address_kind(address1: str, address2: str = "") -> str:
    """'office' | 'street' | 'block' | 'complex' | 'rural' | 'descriptive'."""
    if is_office_pickup(address1, address2):
        return "office"
    tokens = words(address1)
    if any(t in RURAL_WORDS for t in tokens):
        return "rural"
    if tokens and (tokens[0] in STREET_TYPES or (len(tokens) > 1 and tokens[1] in STREET_TYPES)):
        return "street"
    if any(t in BLOCK_WORDS for t in tokens):
        return "block"
    if is_complex_address(address1, address2):
        return "complex"
    return "descriptive"


def address_is_complete(address1: str, address2: str) -> bool:
    """True when the address has what its kind needs (see the module docstring).

    Office pickups always pass; rural and descriptive addresses are judged by word count.
    """
    kind = address_kind(address1, address2)
    if kind in ("office", "complex"):
        return True
    numbers = re.findall(r"\d+", address1)
    if kind == "street":
        # Numbered street + plate (Calle 10 # 20-30), or named avenue + plate (Av Boyacá # 64-30).
        name = next((t for t in words(address1) if t not in STREET_TYPES), "")
        return len(numbers) >= (3 if name[:1].isdigit() else 2)
    if kind == "block":
        tokens = words(address1)
        return any(t in HOUSE_WORDS for t in tokens) and len(numbers) >= 2
    total = len(words(f"{address1} {address2}"))
    if kind == "rural":
        return total >= MIN_RURAL_WORDS
    # No nomenclature: the address itself must describe the place, not just the barrio/apto.
    return len(words(address1)) >= MIN_DESCRIPTIVE_ADDRESS_WORDS and total >= MIN_DESCRIPTIVE_WORDS


def has_neighborhood(address1: str, address2: str) -> bool:
    """True when the address says a barrio: a keyword, or a meaningful word in address2."""
    if any(t in NEIGHBORHOOD_WORDS for t in words(f"{address1} {address2}")):
        return True
    if is_complex_address(address1, address2):
        return True  # the complex name is the place
    leftover = [t for t in words(address2) if t not in UNIT_WORDS and not t.isdigit()]
    return any(len(t) >= 3 for t in leftover)


def blocked_zone(facts: OrderFacts, blocked_keys: list[str]) -> str | None:
    """R1: return the matching blocked zone key, if any."""
    haystack = f"{fold(facts.department)} | {fold(facts.city)}"
    return next((key for key in blocked_keys if fold(key) in haystack), None)


def missing_fields(facts: OrderFacts, require_neighborhood: bool = True) -> list[str]:
    """R2 + R5: what we still need from the customer, in the order we should ask for it."""
    missing: list[str] = []
    if len(facts.customer_name.split()) < 2:
        missing.append("apellido")
    if not facts.phone:
        missing.append("teléfono")
    city = facts.city.strip()
    if not city or re.search(r"\d", city) or len(city) > 40 or facts.city_unrecognized:
        missing.append("ciudad")
    if not address_is_complete(facts.address1, facts.address2):
        missing.append("dirección completa")
    if (
        require_neighborhood
        and address_kind(facts.address1, facts.address2) not in ("rural", "office")
        and not has_neighborhood(facts.address1, facts.address2)
    ):
        missing.append("barrio")
    return missing


def validate(
    facts: OrderFacts, blocked_keys: list[str], require_neighborhood: bool = True
) -> ValidationResult:
    """Apply R1 first, then R2/R5, and return the outcome with the rule and missing fields.

    R1 wins over missing data: a blocked zone is not worth asking the customer to complete.
    """
    zone = blocked_zone(facts, blocked_keys)
    if zone:
        return ValidationResult(
            Outcome.EXCEPTION, "R1", f"R1: zona bloqueada ({zone}); flete alto", ["zona"]
        )
    missing = missing_fields(facts, require_neighborhood)
    if missing:
        rule = "R2" if "ciudad" in missing else "R5"
        return ValidationResult(
            Outcome.NEEDS_INFO, rule, f"{rule}: falta {', '.join(missing)}", missing
        )
    return ValidationResult(Outcome.OK)
