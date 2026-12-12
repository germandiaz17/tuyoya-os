"""Demo mode: a Dropi simulator that sits under the MCP session layer.

TuyOS keeps using the real `McpDropi` client and the real TOON parser: only the transport is
replaced. `DemoMcpSession` answers the same tools with the same text format as Dropi's MCP
server, from fictitious data kept in the `settings` table (key "demo_dropi", so the API and the
worker processes share it without a migration). With a real MCP connected it is hybrid: lookups
(cities, carriers, freight, catalog, statuses) go to Dropi, while orders are always simulated,
so `create_order` never reaches the real account.

Fictitious data (P4): phones 3000000xxx, Dropi ids >= 900000000 (9 digits; real ones have 8),
guides "9" + 11 digits.
"""

import copy
import json
import re
import time
import zlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.models import Order, Setting
from app.services.dropi_mcp import (
    DropiMcpSession,
    McpDropi,
    McpToolResult,
    _fold,
    parse_toon,
)

DEMO_DROPI_BASE = 900_000_000
HISTORY_BASE_ID = 950_000_000  # simulated old orders of the carrier study; hidden in the demo UI
DEMO_PHONE_PREFIX = "3000000"
STATE_KEY = "demo_dropi"
LOG_LIMIT = 100
TZ = ZoneInfo("America/Bogota")


def is_demo_dropi_id(value: Any) -> bool:
    """Demo Dropi ids have 9 digits and start at DEMO_DROPI_BASE (real ones have 8)."""
    text = str(value or "").strip()
    return text.isdigit() and len(text) == 9 and int(text) >= DEMO_DROPI_BASE


CATALOG: dict[int, tuple[str, int]] = {
    2106565: ("CANDELA 300 ML + REGALO", 74900),
    2133430: ("LAMPARA BLOOM", 99900),
    1893918: ("OLLA FREIDORA DE AIRE 4.5 L", 189900),
    2293984: ("POLO PIQUE PREMIUM", 79900),
}

# Products with sizes/colors (Dropi type VARIABLE): product id -> {variation id: label}. A line
# for one of these without a valid `variation_id` is refused, as Dropi does.
VARIATIONS: dict[int, dict[int, str]] = {
    2293984: {
        5001201: "S / Negro",
        5001202: "M / Verde Militar",
        5001203: "L / Verde Militar",
        5001204: "L / Negro",
    },
}

# What Dropi would charge the dropshipper per unit (list_products `sale_price`), not the retail
# price: the traffic light needs it to compute the profit.
DEMO_COST: dict[int, int] = {
    2106565: 13500, 2133430: 38000, 1893918: 62000, 2293984: 28000,
}

# Supplier stock the simulated catalog reports (the demo seed's last snapshots end here).
DEMO_STOCK: dict[int, int] = {2106565: 90282, 2133430: 520, 1893918: 84}
DEMO_VARIATION_STOCK: dict[int, int] = {5001201: 300, 5001202: 250, 5001203: 40, 5001204: 200}

# (id, name)
DEPARTMENTS: list[tuple[int, str]] = [
    (1, "ANTIOQUIA"),
    (2, "ATLANTICO"),
    (3, "BOGOTA D.C."),
    (4, "CUNDINAMARCA"),
    (5, "META"),
    (6, "SANTANDER"),
    (7, "VALLE DEL CAUCA"),
]
# (id, department_id, name, cod_dane)
CITIES: list[tuple[int, int, str, str]] = [
    (1, 3, "BOGOTA", "11001000"),
    (2, 1, "MEDELLIN", "05001000"),
    (3, 1, "BELLO", "05088000"),
    (4, 7, "CALI", "76001000"),
    (5, 2, "BARRANQUILLA", "08001000"),
    (6, 6, "BUCARAMANGA", "68001000"),
    (7, 5, "VILLAVICENCIO", "50001000"),
    (8, 4, "SOACHA", "25754000"),
    (9, 4, "FUSAGASUGA", "25290000"),
    (10, 7, "CALIMA", "76126000"),  # "Cali" also finds it: the exact name wins
]
CARRIERS: list[tuple[int, str]] = [
    (1, "ENVIA"),
    (2, "TCC"),
    (3, "INTERRAPIDISIMO"),
    (4, "COORDINADORA"),
    (5, "VELOCES"),
]
CATEGORIES: list[tuple[int, str]] = [(1, "HOGAR"), (2, "BELLEZA"), (3, "COCINA")]

# Real Dropi texts (checked against tests/fixtures/dropi_statuses.txt).
MENU = [
    "PENDIENTE CONFIRMACION",
    "PENDIENTE",
    "GUIA GENERADA",
    "EN TRANSITO",
    "EN REPARTO",
    "NOVEDAD",
    "NOVEDAD SOLUCIONADA",
    "PARA RECLAMAR EN OFICINA",
    "ENTREGADO",
    "DEVOLUCION EN TRANSITO",
    "DEVOLUCION",
    "CANCELADO",
]
NEXT = {
    "PENDIENTE CONFIRMACION": "PENDIENTE",
    "PENDIENTE": "GUIA GENERADA",
    "GUIA GENERADA": "EN TRANSITO",
    "EN TRANSITO": "EN REPARTO",
    "EN REPARTO": "ENTREGADO",
    "NOVEDAD": "NOVEDAD SOLUCIONADA",
    "NOVEDAD SOLUCIONADA": "EN REPARTO",
    "PARA RECLAMAR EN OFICINA": "ENTREGADO",
    "DEVOLUCION EN TRANSITO": "DEVOLUCION",
}

DEMO_TOOLS: list[dict[str, str]] = [
    {"name": "list_orders", "description": "Lista los pedidos (texto y rango de fechas)."},
    {"name": "get_order", "description": "Detalle y estado de un pedido por su id."},
    {"name": "create_order", "description": "Crea un pedido contraentrega en Dropi."},
    {"name": "quote_shipping", "description": "Cotiza el flete por transportadora."},
    {"name": "search_cities", "description": "Busca ciudades de Dropi por nombre."},
    {"name": "list_departments", "description": "Lista los departamentos."},
    {"name": "list_carriers", "description": "Lista las transportadoras."},
    {"name": "list_products", "description": "Catálogo de productos de Dropi."},
    {"name": "list_categories", "description": "Categorías del catálogo."},
    {"name": "list_statuses", "description": "Estados que puede tener un pedido."},
    {
        "name": "get_customer_fingerprint_profile",
        "description": "Huella del comprador: probabilidad de entrega y de devolución.",
    },
]

PROFILE_RISKY = ("Nuevo", "Riesgosa", 18.0, 82.0)
PROFILE_SAFE = ("Frecuente", "Segura", 87.88, 12.12)
RISKY_PHONES = {"3000000103"}
# Buyers whose orders Dropi's core refuses ("core rejected the request") while the scenario
# "Dropi rechaza el pedido" holds a rejection budget for them (see DemoStore.set_reject).
REJECT_PREFIX = "30000008"
CORE_REJECTED = "core rejected the request"
RISKY_PREFIX = "30000009"
NO_PROFILE_PHONES = {"3000000102"}
NO_PROFILE_TEXT = "No se encontró huella para este teléfono"


def fingerprint_kind(phone: str) -> str:
    """'riesgosa' | 'sin_huella' | 'segura' for a national phone."""
    digits = re.sub(r"\D", "", str(phone or ""))[-10:]
    if digits in RISKY_PHONES or digits.startswith(RISKY_PREFIX):
        return "riesgosa"
    if digits in NO_PROFILE_PHONES:
        return "sin_huella"
    return "segura"


def _now_local() -> datetime:
    return datetime.now(TZ).replace(microsecond=0, tzinfo=None)


def _stamp(moment: datetime | None = None) -> str:
    return (moment or _now_local()).isoformat()


def _city_row(name: str, department: str = "") -> tuple[int, int, str, str] | None:
    """Dropi's city for the text of an order: the exact name, else the name once cleaned the way
    TuyOS cleans it for search_cities ("Cali Valle" -> CALI). The simulator is as forgiving as
    Dropi's panel here, so a city TuyOS could find still creates the order."""
    from app.services.dropi_mcp import _city_candidates

    for candidate in (name, *_city_candidates(name, department)):
        wanted = _fold(candidate)
        found = next((c for c in CITIES if _fold(c[2]) == wanted), None)
        if found:
            return found
    return None


def _guide_for(dropi_id: int) -> str:
    return "9" + f"{(int(dropi_id) * 7919 + 13) % 10**11:011d}"


# --- state -------------------------------------------------------------------------------


def _empty() -> dict[str, Any]:
    return {"next_id": DEMO_DROPI_BASE + 1, "seq": 0, "orders": {}, "log": [], "reject": {}}


def _normalized(value: dict[str, Any] | None) -> dict[str, Any]:
    state = _empty()
    state.update(copy.deepcopy(value or {}))
    return state


class DemoStore:
    """The simulated Dropi account, persisted in one `settings` row (API and worker share it)."""

    def __init__(self, session_factory: Any = None) -> None:
        self._session_factory = session_factory

    def _factory(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory
        import app.db as db

        return db.SessionLocal

    async def load(self) -> dict[str, Any]:
        async with self._factory()() as session:
            row = await session.get(Setting, STATE_KEY)
            return _normalized(row.value if row else None)

    async def mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Run `fn(state)` on the locked row (SELECT ... FOR UPDATE) and commit."""
        for _ in range(3):
            async with self._factory()() as session:
                row = (
                    await session.execute(
                        select(Setting).where(Setting.key == STATE_KEY).with_for_update()
                    )
                ).scalar_one_or_none()
                state = _normalized(row.value if row else None)
                result = fn(state)
                if row is None:
                    session.add(Setting(key=STATE_KEY, value=state))
                else:
                    row.value = state
                try:
                    await session.commit()
                except IntegrityError:  # another process created the row first: try again
                    await session.rollback()
                    continue
                return result
        raise RuntimeError("demo_dropi: could not save the simulated Dropi state")

    # --- reads ---

    async def orders(self) -> list[dict[str, Any]]:
        state = await self.load()
        return sorted(state["orders"].values(), key=lambda o: int(o["order_id"]), reverse=True)

    async def get(self, dropi_id: Any) -> dict[str, Any] | None:
        return (await self.load())["orders"].get(str(dropi_id).strip())

    async def calls_since(self, seq: int) -> list[dict[str, Any]]:
        return [c for c in (await self.load())["log"] if c["seq"] > seq]

    async def current_seq(self) -> int:
        return int((await self.load())["seq"])

    # --- writes ---

    async def add_order(
        self, fields: dict[str, Any], status: str = "PENDIENTE"
    ) -> dict[str, Any]:
        """Create an order (idempotent by shop_order_number: the same number returns the same)."""

        def fn(state: dict[str, Any]) -> dict[str, Any]:
            number = str(fields.get("shop_order_number") or "")
            if number:
                for existing in state["orders"].values():
                    if existing.get("shop_order_number") == number:
                        return copy.deepcopy(existing)
            dropi_id = int(state["next_id"])
            state["next_id"] = dropi_id + 1
            now = _stamp()
            products = [dict(p) for p in fields.get("products") or []]
            record = {
                "order_id": str(dropi_id),
                "status": status,
                "name": fields.get("name", ""),
                "surname": fields.get("surname", ""),
                "phone": re.sub(r"\D", "", str(fields.get("phone", "")))[-10:],
                "dir": fields.get("dir", ""),
                "city": fields.get("city", ""),
                "state": fields.get("state", ""),
                "products": products,
                "total": int(
                    fields.get("total")
                    or sum(int(p["price"]) * int(p["qty"]) for p in products)
                ),
                "shop_order_number": number,
                "tracking_code": None,
                "carrier": None,
                "novelty": "",
                "created_at": now,
                "updated_at": now,
                "history": [{"status": status, "at": datetime.now(TZ).isoformat()}],
            }
            state["orders"][record["order_id"]] = record
            return copy.deepcopy(record)

        return await self.mutate(fn)

    async def set_status(
        self, dropi_id: Any, status: str, novelty: str = ""
    ) -> dict[str, Any] | None:
        def fn(state: dict[str, Any]) -> dict[str, Any] | None:
            record = state["orders"].get(str(dropi_id).strip())
            if record is None:
                return None
            record["status"] = status
            record["novelty"] = novelty
            record["updated_at"] = _stamp()
            if status == "GUIA GENERADA":
                record["tracking_code"] = record.get("tracking_code") or _guide_for(
                    int(record["order_id"])
                )
                record["carrier"] = record.get("carrier") or "ENVIA"
            record["history"].append({"status": status, "at": datetime.now(TZ).isoformat()})
            return copy.deepcopy(record)

        return await self.mutate(fn)

    async def set_reject(self, phone: str, attempts: int) -> None:
        """Dropi's core refuses the next `attempts` create_order calls for this phone."""
        key = re.sub(r"\D", "", str(phone))[-10:]

        def fn(state: dict[str, Any]) -> None:
            if attempts > 0:
                state["reject"][key] = int(attempts)
            else:
                state["reject"].pop(key, None)

        await self.mutate(fn)

    async def take_reject(self, phone: str) -> bool:
        """True (and one attempt used up) while the phone still has rejections left."""
        key = re.sub(r"\D", "", str(phone))[-10:]

        def fn(state: dict[str, Any]) -> bool:
            left = int(state["reject"].get(key, 0))
            if left <= 0:
                return False
            if left == 1:
                state["reject"].pop(key)
            else:
                state["reject"][key] = left - 1
            return True

        return await self.mutate(fn)

    async def log_call(self, entry: dict[str, Any]) -> int:
        def fn(state: dict[str, Any]) -> int:
            state["seq"] = int(state["seq"]) + 1
            state["log"].append({**entry, "seq": state["seq"]})
            state["log"] = state["log"][-LOG_LIMIT:]
            return state["seq"]

        return await self.mutate(fn)

    async def clear(self) -> None:
        def fn(state: dict[str, Any]) -> None:
            state.clear()
            state.update(_empty())

        await self.mutate(fn)


class MemoryStore(DemoStore):
    """Same API, kept in memory: unit tests and previews without a database."""

    def __init__(self) -> None:
        super().__init__(None)
        self._state: dict[str, Any] = _empty()

    async def load(self) -> dict[str, Any]:
        return _normalized(self._state)

    async def mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        state = _normalized(self._state)
        result = fn(state)
        self._state = state
        return result


async def shopify_upload(store: DemoStore, order: Order, settings: Settings) -> dict[str, Any]:
    """What Dropi's Shopify app does on its own: the order lands in PENDIENTE CONFIRMACION."""
    from app.services.risk import _national, dropi_products

    parts = order.customer_name.split()
    products = []
    for line in dropi_products(order, settings) or []:
        entry = CATALOG.get(int(line["id"]))
        products.append(
            {
                "id": int(line["id"]),
                "name": entry[0] if entry else f"PRODUCTO {line['id']}",
                "qty": int(line["quantity"]),
                "price": int(line["price"]),
            }
        )
    fields = {
        "name": parts[0] if parts else "",
        "surname": " ".join(parts[1:]),
        "phone": _national(order.phone),
        "dir": order.address1 + (f", {order.address2}" if order.address2 else ""),
        "city": order.city.upper(),
        "state": order.department.upper(),
        "products": products,
        "total": int(order.total or 0),
        "shop_order_number": order.shopify_name,
    }
    return await store.add_order(fields, "PENDIENTE CONFIRMACION")


# --- TOON writer ---------------------------------------------------------------------------

_BARE_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def _cell(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value == int(value) else repr(round(value, 2))
    text = str(value)
    if (
        text == ""
        or text != text.strip()
        or _BARE_NUMBER.match(text)
        or text in ("null", "true", "false")
        or any(c in text for c in ',":\n')
    ):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return text


def _table(key: str, columns: list[str], rows: list[list[Any]]) -> str:
    head = f"{key}[{len(rows)}]{{{','.join(columns)}}}:"
    return "\n".join([head, *("  " + ",".join(_cell(c) for c in row) for row in rows)])


# --- simulated tools -----------------------------------------------------------------------


def _freight(city_name: str) -> float:
    return 13900 + (zlib.crc32(_fold(city_name).encode()) % 51) * 100


UNAVAILABLE = "La transportadora no está disponible para este envío."


def _carrier_rows(city_name: str) -> list[list[Any]]:
    base = _freight(city_name)
    return [
        ["VELOCES", "normal", None, None, "", UNAVAILABLE],
        ["ENVIA", "normal", base, None, "NACIONAL", None],
        ["TCC", "normal", base + 900, 1498.5, "NACIONAL", None],
        ["INTERRAPIDISIMO", "normal", base + 2300, None, "NACIONAL", None],
        ["COORDINADORA", "normal", base + 3100, None, "NACIONAL", None],
    ]


def _cop(value: float) -> str:
    return "$" + f"{int(value):,}".replace(",", ".")


def _short(text: str, limit: int = 140) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _order_text(record: dict[str, Any]) -> str:
    items = _table(
        "items",
        ["product_id", "product_name", "qty", "unit_price", "subtotal"],
        [
            [p["id"], p["name"], p["qty"], p["price"], int(p["price"]) * int(p["qty"])]
            for p in record["products"]
        ],
    )
    return "\n".join(
        [
            f"order_id: {_cell(record['order_id'])}",
            f"status: {record['status']}",
            "customer:",
            f"  name: {_cell(record['name'] + ' ' + record['surname'])}",
            f"  phone: {_cell(record['phone'])}",
            f"  address: {_cell(record['dir'])}",
            f"  city: {_cell(record['city'])}",
            items,
            f"total: {record['total']}",
            "currency: COP",
            f"created_at: {_cell(record['created_at'])}",
            f"tracking_code: {_cell(record['tracking_code'])}",
            f"shipping_company: {_cell(record['carrier'])}",
            f"updated_at: {_cell(record['updated_at'])}",
        ]
    )


def _search_blob(record: dict[str, Any]) -> str:
    return _fold(
        " ".join(
            str(record.get(k, ""))
            for k in ("order_id", "name", "surname", "phone", "city", "shop_order_number")
        )
    )


def _list_orders_text(records: list[dict[str, Any]], args: dict[str, Any]) -> str:
    today = _now_local().date()
    given_from, given_until = args.get("from"), args.get("until")
    defaulted = not (given_from and given_until)
    until = str(given_until or today.isoformat())[:10]
    since = str(given_from or (today - timedelta(days=30)).isoformat())[:10]
    text = _fold(str(args.get("text_to_search") or ""))
    rows = []
    for rec in records:
        if not (since <= rec["created_at"][:10] <= until):
            continue
        if text and text not in _search_blob(rec):
            continue
        rows.append(
            [
                rec["order_id"],
                rec["status"],
                f"{rec['name']} {rec['surname']}".strip(),
                rec["phone"],
                rec["city"],
                rec["total"],
                "COP",
                "",
                rec["carrier"],
                "CON RECAUDO",
                rec["created_at"],
            ]
        )
    if args.get("result_number"):  # pagination: `start` rows already read, a page of this size
        first = max(int(args.get("start") or 0), 0)
        rows = rows[first:first + int(args["result_number"])]
    columns = (
        "order_id,status,customer_name,customer_phone,city,total,currency,payment_method,"
        "shipping_company,rate_type,created_at"
    ).split(",")
    return "\n".join(
        [
            _table("items", columns, rows),
            f"count: {len(rows)}",
            "applied_range:",
            f"  from: {since}",
            f"  until: {until}",
            f"  defaulted: {'true' if defaulted else 'false'}",
        ]
    )


class _Sim:
    """A simulated tool answer."""

    __slots__ = ("text", "is_error", "summary")

    def __init__(self, text: str, summary: str, is_error: bool = False) -> None:
        self.text, self.summary, self.is_error = text, summary, is_error


def _error(message: str) -> _Sim:
    return _Sim(f"Error: {message}", message, True)


def _log_args(args: dict[str, Any]) -> dict[str, Any]:
    """Arguments for the call log: phones shortened to their last 4 digits, long text cut."""
    clean: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str):
            digits = re.sub(r"\D", "", value)
            if key == "phone" or (
                key == "text_to_search" and len(digits) == 10 and digits == value.strip()
            ):
                value = digits[-4:]
            clean[key] = value[:60]
        elif isinstance(value, dict | list):
            clean[key] = json.loads(json.dumps(value, default=str))
        else:
            clean[key] = value
    if "products" in clean and isinstance(clean["products"], list):
        clean["products"] = [
            {k: p.get(k) for k in ("id", "quantity", "price", "variation_id")
             if isinstance(p, dict) and p.get(k) is not None}
            for p in clean["products"]
        ]
    return clean


class DemoMcpSession:
    """Same surface as `DropiMcpSession` (configured / call_tool / list_tools), simulated."""

    def __init__(self, store: DemoStore | None = None, real: DropiMcpSession | None = None):
        self.store = store or DemoStore()
        self.real = real

    @property
    def configured(self) -> bool:
        return True

    @property
    def real_connected(self) -> bool:
        return self.real is not None and bool(self.real.configured)

    @property
    def mode(self) -> str:
        return "hybrid" if self.real_connected else "demo"

    async def list_tools(self) -> list[dict[str, Any]]:
        if self.real_connected:
            return await self.real.list_tools()  # type: ignore[union-attr]
        return [dict(t) for t in DEMO_TOOLS]

    # --- routing ---

    async def _simulated(self, name: str, args: dict[str, Any]) -> bool:
        if name == "create_order":
            return True
        if not self.real_connected:
            return True
        if name == "get_order":
            return is_demo_dropi_id(args.get("id") or args.get("order_id"))
        if name == "list_orders":
            text = str(args.get("text_to_search") or "").strip()
            if text.startswith(DEMO_PHONE_PREFIX) or is_demo_dropi_id(text):
                return True
            wanted = _fold(text)
            if wanted:
                return any(wanted in _search_blob(r) for r in await self.store.orders())
            return False
        if name == "get_customer_fingerprint_profile":
            phone = re.sub(r"\D", "", str(args.get("phone") or ""))
            return phone[-10:].startswith(DEMO_PHONE_PREFIX)
        return False

    # --- the call ---

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        args = dict(arguments or {})
        simulated = await self._simulated(name, args)
        started = time.monotonic()
        try:
            if simulated:
                result = await self._run_simulated(name, args)
                summary = result.extra.pop("summary")
            else:
                result = await self.real.call_tool(name, args)  # type: ignore[union-attr]
                summary = _short(result.text.splitlines()[0] if result.text else "sin respuesta")
        except Exception as exc:
            await self._log(name, args, f"Error: {exc}", False, 0, simulated)
            raise
        if not simulated and not result.ms:
            result.ms = int((time.monotonic() - started) * 1000)
        await self._log(name, args, summary, not result.is_error, result.ms, simulated)
        return result

    async def _log(
        self, name: str, args: dict[str, Any], summary: str, ok: bool, ms: int, simulated: bool
    ) -> None:
        await self.store.log_call(
            {
                "at": datetime.now(TZ).isoformat(),
                "tool": name,
                "args": _log_args(args),
                "summary": _short(summary),
                "ok": ok,
                "ms": ms,
                "simulated": simulated,
            }
        )

    async def _run_simulated(self, name: str, args: dict[str, Any]) -> McpToolResult:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            sim = _Sim(f"Unknown tool: {name}", f"Unknown tool: {name}", True)
        else:
            sim = await handler(args)
        key = f"{name}:{json.dumps(args, sort_keys=True, default=str)}"
        ms = 60 + zlib.crc32(key.encode()) % 181
        try:
            data = parse_toon(sim.text)
        except Exception:
            data = None
        return McpToolResult(
            tool=name, text=sim.text, data=data, is_error=sim.is_error, ms=ms,
            extra={"summary": sim.summary},
        )

    # --- tools ---

    async def _tool_list_orders(self, args: dict[str, Any]) -> _Sim:
        text = _list_orders_text(await self.store.orders(), args)
        count = int(re.search(r"^count: (\d+)$", text, re.M).group(1))  # type: ignore[union-attr]
        return _Sim(text, f"{count} pedido(s) encontrados")

    async def _tool_get_order(self, args: dict[str, Any]) -> _Sim:
        dropi_id = str(args.get("id") or args.get("order_id") or "").strip()
        record = await self.store.get(dropi_id)
        if record is None:
            return _error(f"No se encontró la orden {dropi_id}")
        return _Sim(_order_text(record), f"Pedido {dropi_id}: {record['status']}")

    async def _tool_create_order(self, args: dict[str, Any]) -> _Sim:
        for field in ("name", "surname", "dir"):
            if not str(args.get(field) or "").strip():
                return _error(f"Falta el campo «{field}» para crear el pedido")
        city = _city_row(str(args.get("city") or ""), str(args.get("state") or ""))
        if city is None:
            return _error(
                f"La ciudad «{args.get('city')}» no existe en Dropi: búscala con search_cities"
            )
        phone = re.sub(r"\D", "", str(args.get("phone") or ""))[-10:]
        if len(phone) != 10 or not phone.startswith("3"):
            return _error("El celular debe tener 10 dígitos y empezar por 3")
        if phone.startswith(REJECT_PREFIX) and await self.store.take_reject(phone):
            return _error(CORE_REJECTED)  # no reason, like the real core
        lines = args.get("products") or []
        if not lines:
            return _error("El pedido necesita al menos un producto")
        products = []
        for line in lines:
            try:
                product_id = int(line["id"])
                qty = int(line.get("quantity") or 1)
                price = int(float(line.get("price") or CATALOG[product_id][1]))
            except (KeyError, TypeError, ValueError):
                return _error("Producto inválido: revisa id, cantidad y precio")
            if product_id not in CATALOG:
                return _error(f"El producto {product_id} no está en el catálogo de Dropi")
            entry = {"id": product_id, "name": CATALOG[product_id][0], "qty": qty, "price": price}
            if product_id in VARIATIONS:
                try:
                    variation = int(line.get("variation_id"))
                except (TypeError, ValueError):
                    variation = 0
                if variation not in VARIATIONS[product_id]:
                    return _error(
                        f"El producto {product_id} tiene talla y color: falta una variación válida"
                    )
                entry["variation_id"] = variation
                entry["variation"] = VARIATIONS[product_id][variation]
            products.append(entry)
        record = await self.store.add_order(
            {
                "name": str(args["name"]).strip(),
                "surname": str(args["surname"]).strip(),
                "phone": phone,
                "dir": str(args["dir"]).strip(),
                "city": city[2],
                "state": str(args.get("state") or ""),
                "products": products,
                "shop_order_number": _shop_number(args),
            },
            "PENDIENTE",
        )
        text = "\n".join(
            [
                f"order_id: {_cell(record['order_id'])}",
                f"status: {record['status']}",
                f"total: {record['total']}",
                "currency: COP",
                f"created_at: {_cell(record['created_at'])}",
            ]
        )
        return _Sim(text, f"Pedido {record['order_id']} creado en {record['status']}")

    async def _tool_quote_shipping(self, args: dict[str, Any]) -> _Sim:
        destination = args.get("destination_city") or {}
        city = next(
            (
                c
                for c in CITIES
                if c[0] == destination.get("id") or c[3] == str(destination.get("dane_code") or "")
            ),
            None,
        )
        if city is None:
            return _error("Ciudad de destino no encontrada: usa search_cities")
        rows = _carrier_rows(city[2])
        text = "\n".join(
            [
                _table(
                    "carriers",
                    ["carrier", "service", "shipping_cost", "insurance", "trajectory", "error"],
                    rows,
                ),
                f"count: {len(rows)}",
                "currency: COP",
            ]
        )
        cheapest = _freight(city[2])
        return _Sim(text, f"{len(rows) - 1} transportadoras con tarifa, desde {_cop(cheapest)}")

    async def _tool_search_cities(self, args: dict[str, Any]) -> _Sim:
        wanted = _fold(str(args.get("name") or ""))
        # Like Dropi: a partial match on the city name ("Cali" also finds "CALIMA"); the whole
        # text must be inside the name, so "Cali Valle" or "Bogotá D.C." find nothing.
        found = sorted(
            (c for c in CITIES if len(wanted) >= 2 and wanted in _fold(c[2])),
            key=lambda c: (_fold(c[2]) != wanted, not _fold(c[2]).startswith(wanted), c[2]),
        )[:10]
        rows = [[c[0], c[1], c[2], c[3], ""] for c in found]
        text = "\n".join(
            [
                _table("items", ["id", "department_id", "name", "cod_dane", "zip_code"], rows),
                f"count: {len(rows)}",
            ]
        )
        return _Sim(text, f"{len(rows)} ciudad(es) para «{args.get('name', '')}»")

    async def _tool_list_departments(self, args: dict[str, Any]) -> _Sim:
        rows = [[i, n] for i, n in DEPARTMENTS]
        text = f"{_table('items', ['id', 'name'], rows)}\ncount: {len(rows)}"
        return _Sim(text, f"{len(rows)} departamentos")

    async def _tool_list_carriers(self, args: dict[str, Any]) -> _Sim:
        rows = [[i, n] for i, n in CARRIERS]
        text = f"{_table('carriers', ['id', 'name'], rows)}\ncount: {len(rows)}"
        return _Sim(text, f"{len(rows)} transportadoras")

    async def _tool_list_products(self, args: dict[str, Any]) -> _Sim:
        lines = [f"items[{len(CATALOG)}]:"]
        for pid, (name, price) in CATALOG.items():
            variations = VARIATIONS.get(pid, {})
            stock = 0 if variations else DEMO_STOCK.get(pid, 100)
            lines += [
                f"  - id: {pid}",
                f"    name: {_cell(name)}",
                f"    sale_price: {DEMO_COST.get(pid, price // 5)}",
                f"    stock: {stock}",
                f"    variations[{len(variations)}]:",
            ]
            for vid, label in variations.items():
                units = DEMO_VARIATION_STOCK.get(vid, 0)
                lines += [f"      - id: {vid}", f"        stock: {units}"]
                values = [v.strip() for v in label.split("/")]
                lines.append(f"        attributes[{len(values)}]{{name,value}}:")
                lines += [f"          ATRIBUTO,{_cell(v)}" for v in values]
        lines.append(f"count: {len(CATALOG)}")
        return _Sim("\n".join(lines), f"{len(CATALOG)} productos en el catálogo")

    async def _tool_list_categories(self, args: dict[str, Any]) -> _Sim:
        rows = [[i, n] for i, n in CATEGORIES]
        text = f"{_table('items', ['id', 'name'], rows)}\ncount: {len(rows)}"
        return _Sim(text, f"{len(rows)} categorías")

    async def _tool_list_statuses(self, args: dict[str, Any]) -> _Sim:
        rows = [[i + 1, n] for i, n in enumerate(MENU)]
        text = f"{_table('items', ['id', 'name'], rows)}\ncount: {len(rows)}"
        return _Sim(text, f"{len(rows)} estados de pedido")

    async def _tool_get_customer_fingerprint_profile(self, args: dict[str, Any]) -> _Sim:
        kind = fingerprint_kind(str(args.get("phone") or ""))
        if kind == "sin_huella":
            return _Sim(NO_PROFILE_TEXT, "Sin huella para este teléfono")
        buyer, label, delivery, returns = PROFILE_RISKY if kind == "riesgosa" else PROFILE_SAFE
        text = "\n".join(
            [
                f"buyer_type: {buyer}",
                f"risk_label: {label}",
                f"delivery_probability: {delivery}",
                f"return_probability: {returns}",
            ]
        )
        return _Sim(text, f"{label}: {int(returns)}% de devoluciones")


class DemoDropi(McpDropi):
    """`DropiClient` over the simulated session (the real McpDropi code, unchanged)."""

    def __init__(
        self, session: DemoMcpSession | None = None, settings: Settings | None = None
    ) -> None:
        if session is None:
            from app.services.dropi_mcp import get_dropi_mcp

            session = DemoMcpSession(real=get_dropi_mcp())
        super().__init__(session, settings)  # type: ignore[arg-type]

    async def wallet_balance(self) -> int | None:
        return 184500


def _shop_number(args: dict) -> str:
    """The Shopify number of a create_order call: its field, else the one in the notes
    ("Pedido Shopify 1146 - TuyOS" -> "#1146"), which is how TuyOS sends it now."""
    if args.get("shop_order_number"):
        return str(args["shop_order_number"])
    found = re.search(r"Pedido Shopify #?(\S+)", str(args.get("notes") or ""))
    return f"#{found.group(1)}" if found else ""
