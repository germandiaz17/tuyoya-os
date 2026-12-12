"""TuyOS FastAPI app: wires the routers, the agents' MCP endpoint and the demo seed.

Why: one process serves the panel API, the Shopify/WhatsApp/Dropi webhooks and /agent/<token>/mcp.
Invariants:
- Panel routers carry the require_auth dependency here; webhooks check their own signatures.
- /api/demo/* is always mounted but answers 404 unless DEMO_MODE=true.
- /agent/<token>/mcp is served by AgentGate and does not appear in OpenAPI.
On failure: with DEMO_MODE a failed seed is logged and the app still starts.
Tests: tests/test_openapi_docs.py, tests/test_demo_api.py
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from app.agent_mcp import AgentGate, mcp
from app.api import auth as auth_api
from app.api import (
    board,
    carriers,
    conversations,
    demo,
    integrations,
    metrics,
    orders,
    push,
    stock,
    sweeps,
    system,
    webhooks_dropi,
    webhooks_shopify,
    webhooks_whatsapp,
)
from app.auth import require_auth
from app.config import get_settings
from app.queue import get_queue

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Seed the demo orders when DEMO_MODE is on, and run the agents' MCP session manager."""
    settings = get_settings()
    if settings.demo_mode:
        log.warning("DEMO_MODE activo: WhatsApp, Shopify y escrituras en Dropi simulados")
        if settings.demo_seed_on_start:
            try:
                from app.services.demo_seed import ensure_seeded

                await ensure_seeded(get_queue())
            except Exception:  # noqa: BLE001
                log.exception("DEMO_MODE: no pude sembrar los pedidos de ejemplo")
    async with mcp.session_manager.run():  # the agents' MCP endpoint (see app.agent_mcp)
        yield


app = FastAPI(
    title="TuyOS API",
    version="0.1.0",
    description=(
        "Order operations for cash-on-delivery dropshipping in Colombia.\n\n"
        "Shopify orders are validated, confirmed by WhatsApp and dispatched to Dropi through its "
        "MCP server; shipment status flows back into the panel.\n\n"
        "Setup, the demo and the architecture are in README.md at the repository root."
    ),
    openapi_tags=[
        {"name": "webhooks", "description": "Inbound webhooks from Shopify, WhatsApp and Dropi."},
        {"name": "auth", "description": "Panel login: admin password to bearer token."},
        {"name": "orders", "description": "Orders, their event log and the owner's actions."},
        {"name": "conversations", "description": "WhatsApp inbox: threads, read marks, text."},
        {"name": "push", "description": "Web Push subscriptions and test notification."},
        {"name": "sweeps", "description": "Shipment sweep: last result and manual run."},
        {"name": "stock", "description": "Stock thermometer: days of supplier stock left."},
        {"name": "metrics", "description": "Métricas: ventas, resultado de Dropi y gasto de Meta."},
        {"name": "carriers", "description": "Transportadoras: ranking por resultados reales y "
                                           "sugerencia de transportadora."},
        {"name": "system", "description": "Connection checks for external services."},
        {"name": "board", "description": "Task board shared by the owner and the agents."},
        {"name": "integrations", "description": "Integration status and the Dropi OAuth login."},
        {"name": "demo", "description": "Demo mode control; every route is 404 outside demo."},
        {"name": "health", "description": "Liveness check."},
    ],
    lifespan=lifespan,
)
app.add_middleware(AgentGate)
app.include_router(webhooks_shopify.router)
app.include_router(auth_api.router)
app.include_router(orders.router, dependencies=[Depends(require_auth)])
app.include_router(conversations.router, dependencies=[Depends(require_auth)])
app.include_router(push.router, dependencies=[Depends(require_auth)])
app.include_router(sweeps.router, dependencies=[Depends(require_auth)])
app.include_router(stock.router, dependencies=[Depends(require_auth)])
app.include_router(metrics.router, dependencies=[Depends(require_auth)])
app.include_router(carriers.router, dependencies=[Depends(require_auth)])
app.include_router(system.router, dependencies=[Depends(require_auth)])
app.include_router(board.router, dependencies=[Depends(require_auth)])
app.include_router(integrations.router)  # auth per route: the OAuth callback is public
app.include_router(webhooks_whatsapp.router)
app.include_router(webhooks_dropi.router)
app.include_router(demo.router)  # every route answers 404 unless DEMO_MODE=true


@app.get("/health", tags=["health"], summary="Liveness check")
async def health() -> dict[str, str]:
    """Return {"status": "ok"} without touching the database or any integration. No auth."""
    return {"status": "ok"}
