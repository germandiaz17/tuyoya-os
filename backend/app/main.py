import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from app.agent_mcp import AgentGate, mcp
from app.api import auth as auth_api
from app.api import (
    board,
    conversations,
    demo,
    integrations,
    orders,
    push,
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


app = FastAPI(title="TuyoYa OS", version="0.1.0", lifespan=lifespan)
app.add_middleware(AgentGate)
app.include_router(webhooks_shopify.router)
app.include_router(auth_api.router)
app.include_router(orders.router, dependencies=[Depends(require_auth)])
app.include_router(conversations.router, dependencies=[Depends(require_auth)])
app.include_router(push.router, dependencies=[Depends(require_auth)])
app.include_router(sweeps.router, dependencies=[Depends(require_auth)])
app.include_router(system.router, dependencies=[Depends(require_auth)])
app.include_router(board.router, dependencies=[Depends(require_auth)])
app.include_router(integrations.router)  # auth per route: the OAuth callback is public
app.include_router(webhooks_whatsapp.router)
app.include_router(webhooks_dropi.router)
app.include_router(demo.router)  # every route answers 404 unless DEMO_MODE=true


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
