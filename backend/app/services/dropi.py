"""Dropi access for the rest of TuyOS: the `DropiClient` contract and client selection.

`get_dropi()` returns, in order:
1. `DemoDropi` (the simulator) when DEMO_MODE is on;
2. `McpDropi` when Dropi's MCP is connected (production);
3. `HttpDropi` (legacy Integrations API) when DROPI_INTEGRATION_KEY is set;
4. `NullDropi`, which reports `configured = False`, so sweeps and dispatch do nothing.
Invariants:
- Callers use only the `DropiClient` methods below; no caller knows which client it got.
- Failures are DropiError subclasses (re-exported from dropi_errors).
- Clients are cached; `reset_clients()` forgets them (tests, switching demo mode).
Tests: tests/test_dropi_mcp.py, tests/test_demo_dropi.py, tests/test_dropi_http.py
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from app.services.dropi_errors import (  # noqa: F401  (re-exports)
    DropiAuthError,
    DropiError,
    DropiRejected,
    DropiUnavailable,
    safe_error,
)
from app.services.dropi_status import classify

map_status = classify  # one classifier for every caller (see dropi_status.py)


@dataclass(slots=True)
class DropiOrder:
    dropi_id: str
    status: str  # Dropi's own text, e.g. "EN REPARTO"
    tracking_code: str | None = None
    carrier: str | None = None


# Dropi's quote says how a carrier reaches the town. These two mean it has no branch of its own
# there (the parcel is handed to another carrier), so nobody can pick it up at an office.
INDIRECT_TRAJECTORIES = ("reexped", "otras poblaciones")


class QuoteList(list):
    """Quotes from `quote_shipping` plus what the city lookup learned (MCP client only).

    `city_found` is False when Dropi has no city by that name (an empty list then means "unknown
    city", not "no carrier covers it"); `dropi_city` is Dropi's own spelling of the city.
    """

    city_found: bool = True
    dropi_city: str = ""


@dataclass(slots=True)
class CarrierQuote:
    carrier: str
    cost: float  # one-way freight in COP, insurance included
    carrier_id: int | None = None
    trajectory: str = ""  # Dropi's "trajectory"; see INDIRECT_TRAJECTORIES

    @property
    def direct(self) -> bool:
        """True when the carrier serves the town itself (so it has a branch to pick up at)."""
        return not any(m in self.trajectory.lower() for m in INDIRECT_TRAJECTORIES)


@dataclass(slots=True)
class Fingerprint:
    """What Dropi knows about the buyer. Probabilities are 0-100 and do not add up to 100."""

    delivery_probability: int
    return_probability: int
    risk_label: str = ""

    @property
    def has_data(self) -> bool:
        return bool(self.delivery_probability or self.return_probability)


@dataclass(slots=True)
class ProductStock:
    """The supplier's stock of one Dropi product.

    `stock` is the product total: for a product with variations, the sum of their stocks
    (Dropi's own product row says 0 for those). `variations` maps variation id to
    (stock, label), where the label is the attribute values joined with " / ".
    """

    id: int
    name: str
    stock: int
    variations: dict[int, tuple[int, str]] = field(default_factory=dict)


@dataclass(slots=True)
class DropiOrderRequest:
    name: str
    surname: str
    phone: str  # national format, digits only
    address: str
    department: str
    city: str
    products: list[dict]  # {"id", "price", "quantity"}
    shop_order_id: str
    shop_order_number: str
    rate_type: str = "CON RECAUDO"
    carrier_id: int | None = None
    total_order: int = 0  # what the customer pays; 0 = sum of the products
    email: str = ""  # Dropi's server fails when the field is missing, even though it is optional


@dataclass(slots=True)
class DropiCreated:
    dropi_id: str
    status: str = ""


class DropiClient(Protocol):
    configured: bool

    async def get_orders(self, dropi_ids: list[str]) -> list[DropiOrder]:
        """Current Dropi status of each id; ids Dropi does not return are left out."""
        ...

    async def wallet_balance(self) -> int | None:
        """Wallet balance in COP, or None when the client cannot know it (the MCP cannot)."""
        ...

    async def quote_shipping(
        self, city: str, department: str, products: list[dict]
    ) -> list[CarrierQuote]:
        """Carrier quotes; [] means no carrier covers the city. Raises DropiError on failure."""
        ...

    async def fingerprint(self, phone: str) -> Fingerprint | None:
        """Buyer history for rule R3; None means "no history". Raises DropiError on failure."""
        ...

    async def product_costs(self, wanted: dict[int, str]) -> dict[int, float]:
        """What each Dropi product costs us (COP per unit). `wanted` maps product id to a search
        word; ids Dropi does not list are left out. Raises DropiError on failure."""
        ...

    async def product_stock(self, wanted: dict[int, str]) -> dict[int, ProductStock]:
        """The supplier's stock of each Dropi product (and its variations). `wanted` maps product
        id to a search word; ids Dropi does not list are left out. Raises DropiError on failure."""
        ...

    async def create_order(self, request: DropiOrderRequest) -> DropiCreated:
        """Create the order in Dropi. Callers must look with `find_orders` first."""
        ...

    async def order_history(self, since: date, until: date) -> list[dict]:
        """Raw Dropi order rows (order_id, status, shipping_company, city, created_at...) created
        between the two dates, any number of days (read in windows of at most 90, paginated).
        For the carrier study. Raises DropiError on failure."""
        ...

    async def find_orders(self, phone: str, name: str = "", days: int = 10) -> list[DropiOrder]:
        """Recent Dropi orders of this customer (Shopify uploads orders to Dropi on its own)."""
        ...


class NullDropi:
    """No Dropi connected: `configured` is False, so sweeps and dispatch skip."""

    configured = False

    async def get_orders(self, dropi_ids: list[str]) -> list[DropiOrder]:
        return []

    async def wallet_balance(self) -> int | None:
        return None

    async def quote_shipping(
        self, city: str, department: str, products: list[dict]
    ) -> list[CarrierQuote]:
        return []

    async def fingerprint(self, phone: str) -> Fingerprint | None:
        return None

    async def product_costs(self, wanted: dict[int, str]) -> dict[int, float]:
        return {}

    async def product_stock(self, wanted: dict[int, str]) -> dict[int, ProductStock]:
        return {}

    async def create_order(self, request: DropiOrderRequest) -> DropiCreated:
        raise RuntimeError("Dropi is not configured")

    async def find_orders(self, phone: str, name: str = "", days: int = 10) -> list[DropiOrder]:
        return []

    async def order_history(self, since: date, until: date) -> list[dict]:
        return []


_null = NullDropi()
_http: DropiClient | None = None
_mcp: DropiClient | None = None
_demo: DropiClient | None = None
_demo_session: object | None = None


def _demo_dropi() -> DropiClient:
    """Demo mode: always the simulator (hybrid when a real MCP is connected)."""
    global _demo, _demo_session
    from app.services.demo_dropi import DemoDropi, DemoMcpSession
    from app.services.dropi_mcp import get_dropi_mcp

    if _demo is None:
        _demo_session = DemoMcpSession(real=get_dropi_mcp())
        _demo = DemoDropi(_demo_session)  # type: ignore[arg-type]
    return _demo


def active_dropi_mcp():
    """The MCP session the assistant's tools use: the simulator in demo mode, else the real one."""
    from app.config import get_settings
    from app.services.dropi_mcp import get_dropi_mcp

    if get_settings().demo_mode:
        _demo_dropi()
        return _demo_session
    return get_dropi_mcp()


def reset_clients() -> None:
    """Forget the cached clients (tests, and switching demo mode on or off)."""
    global _http, _mcp, _demo, _demo_session
    _http = _mcp = _demo = _demo_session = None


def get_dropi() -> DropiClient:
    """Dropi MCP connected -> McpDropi; else Integrations API key -> HTTP; else a placeholder.

    Demo mode: always the simulator (see app/services/demo_dropi.py)."""
    global _http, _mcp
    from app.config import get_settings
    from app.services.dropi_mcp import McpDropi, get_dropi_mcp

    if get_settings().demo_mode:
        return _demo_dropi()
    mcp = get_dropi_mcp()
    if mcp.configured:
        if _mcp is None or getattr(_mcp, "_session", None) is not mcp:
            _mcp = McpDropi(mcp)
        return _mcp
    settings = get_settings()
    if not settings.dropi_integration_key:
        return _null
    if _http is None:
        from app.services.dropi_http import HttpDropi

        _http = HttpDropi(settings)
    return _http
