"""Carriers API: ranking by real outcomes, a suggestion for a hypothetical order, manual sync.

Why: the Transportadoras page shows which carrier delivers best (overall and per department),
the policy in force, and a simulator; the owner can refresh the history from Dropi.
Percentages are 0-100 with one decimal, money is int COP, unknown is null.

GET /api/carriers?days=180  (days 7..730, default 180)
  {"days": 180, "policy": "entrega"|"ganancia"|"barata", "prior": 70.0,
   "synced_at": "2026-12-11T09:10:20+00:00" | null, "notes": [str],
   "ranking": [{"carrier": "ENVIA", "score": 84.1, "p": 84.1, "confidence": "alta"|"media"|"baja",
                "sample": int, "shipped": int, "delivered": int, "returned": int,
                "in_flight": int, "effectiveness": float|null, "return_rate": float|null,
                "novelty_rate": float|null, "novelty_recovery": float|null,
                "office_rate": float|null, "avg_days_to_deliver": float|null,
                "avg_freight": int|null, "cost_per_delivery": int|null, "verdict": str}],
   "by_department": [{"department": "Tolima", "best": "ENVIA"|null,
                      "carriers": [{"carrier", "p", "sample", "delivered", "returned",
                                    "confidence"}]}]}
  `ranking` is sorted best first (by p); `p`/`score` are the smoothed national delivery
  probability (shrunk toward `prior`); `sample` = closed orders (delivered + returned).

GET /api/carriers/suggest?city=&department=&total=&products=
  `products` optional: comma-separated product keys or Dropi ids, each with an optional ":qty"
  (e.g. "candela:2,polo"); empty = the first mapped product, one unit.
  {"policy": str, "chosen": "ENVIA"|null, "reason": str,
   "quotes": [{"carrier": str, "cost": int, "p": float,
               "level": "ciudad"|"departamento"|"nacional"|"previo", "sample": int,
               "expected_value": int, "chosen": bool, "reason": str}]}
  `quotes` is best first. 422 {"detail"} for bad input (no city, total <= 0, unknown product,
  city unknown to Dropi); 503 {"detail"} when Dropi is not connected or fails.

POST /api/carriers/sync
  {"queued": true}  (enqueues `sync_carrier_history`; one job per minute at most)

The order detail (GET /api/orders/{id}) carries "carrier_choice":
  {"policy", "chosen", "cheapest", "reason", "quotes": [same quote shape as above]} | null
Tests: tests/test_carriers.py
"""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import Order
from app.queue import JobQueue, get_queue
from app.services import carriers
from app.services.dropi import get_dropi
from app.services.dropi_errors import DropiError, safe_error
from app.services.risk import _match_total

router = APIRouter(prefix="/api/carriers", tags=["carriers"])
AUTH = {401: {"description": "Token del panel ausente, inválido o vencido"}}


@router.get("", summary="Ranking de transportadoras", responses=AUTH)
async def get_report(
    days: int = Query(carriers.SCORE_DAYS, ge=7, le=730,
                      description="Días de historial que se leen"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Cada transportadora con su probabilidad de entrega suavizada (score), entregas,
    devoluciones, novedades, recuperación de novedades, oficina, días y flete, más la mejor por
    departamento y la política de elección vigente. Sale del historial de Dropi y de los
    pedidos de TuyOS."""
    return await carriers.compute_report(session, settings, days)


def _products(text: str, settings: Settings, total: int) -> list[dict]:
    """Dropi product lines of the simulator: "candela:2,polo", Dropi ids too; empty = the first
    mapped product. The total is spread over the lines (the price only matters for the quote)."""
    mapping = settings.product_map
    wanted: list[tuple[int, int]] = []
    for token in (t.strip() for t in text.split(",") if t.strip()):
        name, _, qty = token.partition(":")
        key = name.strip().lower()
        pid = mapping.get(key) or (int(key) if key.isdigit() else None)
        if pid is None:
            raise HTTPException(status_code=422, detail=f"Producto desconocido: {name.strip()}")
        if qty and not qty.strip().isdigit():
            raise HTTPException(status_code=422, detail=f"Cantidad inválida: {token}")
        wanted.append((pid, max(int(qty or 1), 1)))
    if not wanted:
        if not mapping:
            raise HTTPException(status_code=422, detail="No hay productos configurados")
        wanted = [(next(iter(mapping.values())), 1)]
    units = sum(q for _, q in wanted)
    lines = [{"id": pid, "price": total / units, "quantity": qty} for pid, qty in wanted]
    return _match_total(lines, float(total))


@router.get("/suggest", summary="Sugerir transportadora para un pedido hipotético",
            responses={**AUTH, 422: {"description": "Datos inválidos"},
                       503: {"description": "Dropi no está conectado o falló"}})
async def suggest(
    city: str = Query("", description="Ciudad de destino"),
    department: str = Query("", description="Departamento de destino"),
    total: int = Query(0, description="Total del pedido en COP"),
    products: str = Query("", description="Claves o ids de producto, «clave:cantidad»"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Cotiza el destino en Dropi (MCP) y ordena las transportadoras con la política vigente:
    probabilidad de entrega suavizada, costo, valor esperado y la elegida."""
    if not city.strip():
        raise HTTPException(status_code=422, detail="Indica la ciudad")
    if total <= 0:
        raise HTTPException(status_code=422, detail="El total debe ser mayor que cero")
    lines = _products(products, settings, total)
    dropi = get_dropi()
    if not dropi.configured:
        raise HTTPException(status_code=503, detail="Dropi no está conectado")
    try:
        quotes = list(await dropi.quote_shipping(city.strip(), department.strip(), lines))
    except DropiError as exc:
        detail = getattr(exc, "detail", "") or str(exc)
        raise HTTPException(
            status_code=503, detail=f"Dropi falló al cotizar ({safe_error(detail, 160)})"
        ) from exc
    policy = carriers.policy_of(settings)
    if not quotes:
        if getattr(quotes, "city_found", True) is False:
            raise HTTPException(status_code=422,
                                detail=f"Dropi no reconoce la ciudad «{city.strip()}»")
        return {"policy": policy, "chosen": None,
                "reason": "Ninguna transportadora cubre el destino", "quotes": []}
    scores = await carriers.load_scores(session, datetime.now(UTC))
    order = Order(city=city.strip(), department=department.strip(), total=Decimal(total))
    ranked = carriers.rank_quotes(order, quotes, scores, settings,
                                  carriers.known_goods_cost(lines, settings))
    best = ranked[0]
    carriers.finalize(ranked, best, order, settings)
    return {"policy": policy, "chosen": best.carrier, "reason": best.reason,
            "quotes": [r.as_dict() for r in ranked]}


@router.post("/sync", summary="Actualizar el historial de transportadoras ahora",
             responses=AUTH)
async def sync_history(queue: JobQueue = Depends(get_queue)) -> dict[str, bool]:
    """Encola el trabajo sync_carrier_history (uno por minuto como máximo) y responde sin
    esperar."""
    minute = f"{datetime.now(UTC):%Y%m%d%H%M}"
    await queue.enqueue("sync_carrier_history", job_id=f"carrier_sync:manual:{minute}")
    return {"queued": True}
