"""Metrics API: real numbers per product, campaign assignment and a manual Meta sync.

Why: the Métricas page reads one report (sales, outcome and ad spend) and lets the owner say
which product each Meta campaign advertises.
Invariants:
- Reading only computes from stored data; syncing only enqueues `sync_meta_insights`.
- A campaign assignment is a product key of the product map or "ignore"; null removes it.
- The sync job id carries the minute, so double clicks collapse into one job.
Tests: tests/test_metrics.py
"""

from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import AdSpendDaily, Setting
from app.queue import JobQueue, get_queue
from app.services import metrics
from app.services.meta_ads import today_bogota

router = APIRouter(prefix="/api/metrics", tags=["metrics"])
AUTH = {401: {"description": "Token del panel ausente, inválido o vencido"}}


class CampaignAssignment(BaseModel):
    product_key: str | None = Field(
        None, description="Clave de producto, «ignore» para excluirla, o null para quitar la regla"
    )


@router.get("", summary="Obtener las métricas del negocio", responses={**AUTH, 422: {
    "description": "Fechas inválidas"}})
async def get_metrics(
    from_: date | None = Query(None, alias="from", description="Primer día (AAAA-MM-DD, Bogotá)"),
    to: date | None = Query(None, description="Último día (AAAA-MM-DD, Bogotá)"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Ventas (Shopify), resultado (Dropi) y gasto (Meta) por producto y en total para el
    período, con ganancia real y proyectada, CPA efectivo, campañas y serie diaria. Sin fechas:
    los últimos 7 días incluyendo hoy."""
    try:
        start, end = metrics.parse_range(from_, to, today_bogota())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await metrics.compute(session, settings, start, end)


@router.put("/campaigns/{campaign_id}", summary="Asignar una campaña a un producto",
            responses={**AUTH, 422: {"description": "Producto desconocido"}})
async def assign_campaign(
    campaign_id: str,
    body: CampaignAssignment,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Guarda a qué producto pertenece una campaña de Meta (`product_key`), la excluye con
    «ignore» o quita la regla con null (vuelve la asignación automática por nombre)."""
    keys = list(settings.product_map)
    value = body.product_key
    if value is not None and value != metrics.IGNORE and value not in keys:
        raise HTTPException(status_code=422, detail=f"Producto desconocido: {value}")
    row = await session.get(Setting, metrics.CAMPAIGN_SETTING)
    current = dict(row.value) if row and row.value else {}
    if value is None:
        current.pop(campaign_id, None)
    else:
        current[campaign_id] = value
    if row is None:
        session.add(Setting(key=metrics.CAMPAIGN_SETTING, value=current))
    else:
        row.value = current
    await session.commit()
    name = (await session.execute(
        select(AdSpendDaily.campaign_name).where(AdSpendDaily.campaign_id == campaign_id)
        .order_by(AdSpendDaily.day.desc()).limit(1)
    )).scalar() or ""
    key, source = metrics.campaign_key(campaign_id, name, current, settings.campaign_aliases, keys)
    return {"campaign_id": campaign_id, "product_key": key, "source": source}


@router.post("/sync", summary="Sincronizar Meta ahora", responses=AUTH)
async def sync_meta(queue: JobQueue = Depends(get_queue)) -> dict[str, bool]:
    """Encola el trabajo sync_meta_insights (uno por minuto como máximo) y responde sin esperar."""
    minute = f"{datetime.now(UTC):%Y%m%d%H%M}"
    await queue.enqueue("sync_meta_insights", job_id=f"meta_sync:manual:{minute}")
    return {"queued": True}
