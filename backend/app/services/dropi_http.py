"""Legacy Dropi Integrations API client (sandbox, https://test-api.dropi.co/integrations).

Why: kept from before the official MCP; `get_dropi()` uses it only when no MCP is connected
and DROPI_INTEGRATION_KEY is set. The MCP path (`dropi_mcp.py`) is the one in production.
Built from Dropi's integration PDF: what the PDF defines is implemented as written (headers,
create order, orders by id). The shape of the *responses* of the city list and the freight
quote is not in the PDF, so those parsers are tolerant and unconfirmed against the sandbox.
Every call goes through DROPI_PROXY (SOCKS tunnel through the whitelisted VPS) when it is set.
Tests: tests/test_dropi_http.py
"""

import json
import logging
import unicodedata
from typing import Any

import httpx

from app.config import Settings
from app.services.dropi import (
    CarrierQuote,
    DropiCreated,
    DropiOrder,
    DropiOrderRequest,
    Fingerprint,
)
from app.services.dropi_errors import DropiError  # noqa: F401  (re-export for older imports)

log = logging.getLogger(__name__)

DANE_KEYS = ("cod_dane", "dane_code", "codigo_dane", "dane", "cod_dane_ciudad")
CARRIER_NAME_KEYS = ("nombre", "name", "transportadora", "distribution_company", "carrier")
CARRIER_COST_KEYS = ("precioEnvio", "precio_envio", "valor", "costo", "cost", "price", "flete")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).strip().upper()


def _first(item: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if item.get(key) not in (None, ""):
            return item[key]
    return None


def _items(payload: Any) -> list[dict]:
    """The list of records inside a response, wherever Dropi nests it."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("objects", "data", "result", "cities"):
            if key in payload:
                return _items(payload[key])
        # {"objects": {"cities": [...]}}-style wrappers: the one key holding a list of records.
        lists = [
            v for v in payload.values() if isinstance(v, list) and v and isinstance(v[0], dict)
        ]
        if len(lists) == 1:
            return _items(lists[0])
    return []


class HttpDropi:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._s = settings
        self._client = client or httpx.AsyncClient(
            base_url=settings.dropi_base_url.rstrip("/"),
            proxy=settings.dropi_proxy or None,
            timeout=30,
        )
        self._dane: dict[tuple[str, str], str] = {}

    @property
    def configured(self) -> bool:
        return bool(self._s.dropi_integration_key)

    async def _call(self, method: str, path: str, json: Any = None) -> Any:
        try:
            response = await self._client.request(
                method,
                path,
                json=json,
                headers={"dropi-integration-key": self._s.dropi_integration_key},
            )
        except httpx.HTTPError as exc:
            raise DropiError(f"Dropi no respondió: {exc}") from exc
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code >= 400 or (
            isinstance(data, dict) and data.get("isSuccess") is False
        ):
            message = data.get("message") if isinstance(data, dict) else response.text[:200]
            raise DropiError(f"Dropi {response.status_code}: {message}")
        return data

    # --- orders -------------------------------------------------------------------------

    async def find_orders(self, phone: str, name: str = "", days: int = 10) -> list[DropiOrder]:
        return []  # the integrations API has no search; the Dropi MCP client implements it

    async def order_history(self, since, until) -> list[dict]:
        return []  # the carrier study reads Dropi only through the MCP

    async def create_order(self, request: DropiOrderRequest) -> DropiCreated:
        total = request.total_order or sum(
            int(p["price"]) * int(p["quantity"]) for p in request.products
        )
        body: dict[str, Any] = {
            "calculate_costs_and_shiping": True,
            "state": request.department.upper(),
            "city": request.city.upper(),
            "name": request.name,
            "surname": request.surname,
            "dir": request.address,
            "client_email": request.email,
            "notes": "",
            "payment_method_id": 1,
            "phone": request.phone,
            "rate_type": request.rate_type,
            "type": "FINAL_ORDER",
            "total_order": int(total),
            "shop_order_id": request.shop_order_id,
            "products": [
                {
                    "id": int(p["id"]),
                    "price": int(p["price"]),
                    "variation_id": None,
                    "quantity": int(p["quantity"]),
                }
                for p in request.products
            ],
        }
        if request.carrier_id:
            body["distributionCompany"] = {"id": request.carrier_id}
        data = await self._call("POST", "/orders/myorders", body)
        objects = data.get("objects") if isinstance(data, dict) else None
        dropi_id = objects.get("id") if isinstance(objects, dict) else None
        if dropi_id is None:
            raise DropiError(f"Dropi creó la orden pero no devolvió su id: {str(data)[:200]}")
        status = str(objects.get("status") or "")
        return DropiCreated(dropi_id=str(dropi_id), status=status)

    async def generate_guide(self, dropi_id: str) -> str:
        """Ask Dropi to generate the carrier guide; returns the status it reports."""
        data = await self._call("PUT", f"/orders/myorders/{dropi_id}", {"status": "GUIA_GENERADA"})
        objects = data.get("objects") if isinstance(data, dict) else None
        if isinstance(objects, list):
            objects = objects[0] if objects else None
        status = objects.get("status") if isinstance(objects, dict) else None
        return str(status or "GUIA_GENERADA")

    async def get_orders(self, dropi_ids: list[str]) -> list[DropiOrder]:
        found: list[DropiOrder] = []
        for dropi_id in dropi_ids:
            try:
                data = await self._call("GET", f"/orders/myorders/{dropi_id}")
            except DropiError as exc:
                log.warning("dropi get_orders %s: %s", dropi_id, exc)
                continue
            objects = data.get("objects") if isinstance(data, dict) else None
            if isinstance(objects, list):
                objects = objects[0] if objects else None
            if not isinstance(objects, dict) or not objects.get("status"):
                continue
            found.append(
                DropiOrder(
                    dropi_id=str(dropi_id),
                    status=str(objects["status"]),
                    tracking_code=objects.get("shipping_guide") or None,
                    carrier=objects.get("shipping_company") or None,
                )
            )
        return found

    # --- quote ------------------------------------------------------------------------

    async def _city_dane(self, city: str, department: str) -> str | None:
        key = (_fold(city), _fold(department))
        if key in self._dane:
            return self._dane[key]
        departments = _items(await self._call("GET", "/department"))
        department_id = next(
            (d.get("id") for d in departments if _fold(str(d.get("name", ""))) == key[1]), None
        )
        if department_id is None:
            return None
        cities = _items(
            await self._call(
                "POST",
                "/trajectory/bycity",
                {"rate_type": "CON RECAUDO", "department_id": department_id},
            )
        )
        for item in cities:
            if _fold(str(item.get("name", ""))) == key[0]:
                dane = _first(item, DANE_KEYS)
                if dane:
                    self._dane[key] = str(dane).strip()
                    return self._dane[key]
        return None

    def _origin_dane(self, products: list[dict]) -> str:
        """Origin DANE of the order: the first product's own entry, else the default."""
        try:
            origins = json.loads(self._s.dropi_origin_danes or "{}")
        except ValueError:
            origins = {}
        for product in products:
            dane = origins.get(str(product.get("id")))
            if dane:
                return str(dane)
        if self._s.dropi_sender_dane:
            return self._s.dropi_sender_dane
        raise DropiError(
            "Falta el DANE de origen: agrégalo en DROPI_ORIGIN_DANES (por producto) "
            "o en DROPI_SENDER_DANE"
        )

    async def quote_shipping(
        self, city: str, department: str, products: list[dict]
    ) -> list[CarrierQuote]:
        origin = self._origin_dane(products)
        destination = await self._city_dane(city, department)
        if destination is None:
            return []
        amount = sum(int(p["price"]) * int(p["quantity"]) for p in products)
        data = await self._call(
            "POST",
            "/orders/cotizaEnvioTransportadoraV2",
            {
                "EnvioConCobro": True,
                "amount": amount,
                "ciudad_destino": {"cod_dane": destination},
                "ciudad_remitente": {"cod_dane": origin},
            },
        )
        quotes: list[CarrierQuote] = []
        for item in _items(data):
            if item.get("error"):  # e.g. "Servientrega temporalmente fuera de servicio."
                continue
            name = _first(item, CARRIER_NAME_KEYS)
            priced = item.get("objects") if isinstance(item.get("objects"), dict) else item
            cost = _first(priced, CARRIER_COST_KEYS)
            if name is None or cost is None:
                continue
            insurance = priced.get("seguroEnvio") or 0
            try:
                quotes.append(
                    CarrierQuote(
                        carrier=str(name),
                        cost=float(cost) + float(insurance),
                        carrier_id=item.get("transportadora_id") or item.get("id") or None,
                    )
                )
            except (TypeError, ValueError):
                continue
        if not quotes and any(not i.get("error") for i in _items(data)):
            raise DropiError(f"No entiendo la cotización de Dropi: {str(data)[:300]}")
        return quotes

    # --- not offered by the Integrations API -------------------------------------------

    async def fingerprint(self, phone: str) -> Fingerprint | None:
        return None  # buyer history is not part of the Integrations API (rule R3 passes)

    async def product_costs(self, wanted: dict[int, str]) -> dict[int, float]:
        return {}  # the legacy API has no catalog call; costs come from DROPI_PRODUCT_COST

    async def product_stock(self, wanted: dict[int, str]) -> dict[int, Any]:
        return {}  # the legacy API cannot read the catalog stock

    async def wallet_balance(self) -> int | None:
        return None
