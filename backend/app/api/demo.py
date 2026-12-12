"""Demo mode control API (/api/demo/*). Every route answers the usual 404 unless DEMO_MODE=true.

The Demo panel drives the real flow with these: a store order arrives, the customer answers,
TuyOS creates the order in Dropi through the MCP session, Dropi changes the shipment status...
Each call returns what it changed (events, WhatsApp messages, Dropi MCP calls) so the panel can
show it step by step. See app/services/demo.py for how each step reuses the production code.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.orders import EventOut, OrderOut
from app.api.params import INT32_MAX, RowId
from app.auth import require_auth
from app.config import Settings, get_settings
from app.db import get_session
from app.models import Message, Order, OrderEvent, OrderStatus, Setting
from app.queue import JobQueue, get_queue
from app.services.demo import (
    CUSTOMERS,
    DEMO_SHOPIFY_BASE,
    HISTORY_FIRST,
    HISTORY_LAST,
    DemoError,
    InlineJobs,
    advance_dropi,
    create_store_order,
    customer_says,
    reset_demo,
    run_job,
)
from app.services.demo_dropi import HISTORY_BASE_ID, MENU, NEXT, DemoStore, fingerprint_kind
from app.services.demo_scenarios import run_scenario
from app.services.demo_seed import seed
from app.services.demo_whatsapp import settle_messages
from app.services.dropi import active_dropi_mcp
from app.services.dropi_status import normalize
from app.services.shopify import normalize_phone


def require_demo(settings: Settings = Depends(get_settings)) -> None:
    if not settings.demo_mode:
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/api/demo", tags=["demo"], dependencies=[Depends(require_demo)])

AUTH = [Depends(require_auth)]
LABELS = {
    OrderStatus.RECEIVED: "recibido",
    OrderStatus.VALIDATED: "validado",
    OrderStatus.NEEDS_INFO: "faltan datos",
    OrderStatus.AWAITING_CONFIRMATION: "esperando confirmación del cliente",
    OrderStatus.CONFIRMED: "confirmado",
    OrderStatus.AWAITING_GUIDE: "esperando guía",
    OrderStatus.DISPATCHED: "despachado",
    OrderStatus.IN_TRANSIT: "en tránsito",
    OrderStatus.AT_OFFICE: "en oficina",
    OrderStatus.INCIDENT: "con novedad",
    OrderStatus.DELIVERED: "entregado",
    OrderStatus.RETURNING: "en devolución",
    OrderStatus.RETURNED: "devuelto",
    OrderStatus.CANCELLED: "cancelado",
    OrderStatus.EXCEPTION: "requiere tu decisión",
    OrderStatus.TEST: "de prueba",
}


# --- schemas -------------------------------------------------------------------------------


class DemoInfoOut(BaseModel):
    """Demo mode flags the login page reads before authenticating."""
    demo: Literal[True] = True
    password_hint: str | None
    dropi_mode: Literal["demo", "hybrid"]
    whatsapp: str = "simulado"
    shopify: str = "simulado"
    claude: bool


class NewOrderIn(BaseModel):
    """Scenario and product for a simulated store order."""
    scenario: Literal["normal", "riesgoso", "faltan_datos", "shopify_sube"] = "normal"
    product: Literal["candela", "bloom", "olla"] = "candela"


class InboundIn(BaseModel):
    """Simulated customer message, addressed by order or by demo phone."""
    text: str = Field(min_length=1, max_length=500)
    order_id: int | None = Field(default=None, ge=1, le=INT32_MAX)
    phone: str | None = None


class DropiAdvanceIn(BaseModel):
    """Target Dropi status (default: the next one) and optional novelty."""
    status: str | None = None
    novelty: str = Field(default="", max_length=120)


class RunIn(BaseModel):
    """Which background job to run inline."""
    job: Literal["dispatch", "sync", "sweep"]


class ScenarioIn(BaseModel):
    """One of the "Funciones nuevas" scenarios (see app/services/demo_scenarios.py)."""
    key: Literal[
        "dropi_rechaza", "ciudad", "talla_color", "palabras_naturales",
        "novedad_sin_respuesta", "mensaje_sin_respuesta", "integracion_caida",
        "integracion_restablecida",
    ]


class DemoCall(BaseModel):
    """One Dropi MCP call recorded by the simulator."""
    seq: int
    at: str
    tool: str
    args: dict
    summary: str
    ok: bool
    ms: int
    simulated: bool


class DemoMessageOut(BaseModel):
    """WhatsApp message exchanged with a demo phone."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    direction: Literal["inbound", "outbound"]
    body: str
    template: str | None
    status: str
    created_at: datetime


class DemoDropiOrderOut(BaseModel):
    """Order as the simulated Dropi holds it."""
    dropi_id: str
    status: str
    customer_name: str
    phone: str
    city: str
    total: int
    tracking_code: str | None
    carrier: str | None
    shop_order_number: str
    novelty: str
    updated_at: str
    next_status: str | None


class DemoPhoneOut(BaseModel):
    """Demo phone and its customer-history profile."""
    phone: str
    name: str
    profile: Literal["segura", "riesgosa", "sin_huella"]


class DemoStepOut(BaseModel):
    """What one demo step changed: events, messages and Dropi calls."""
    ok: bool = True
    message: str
    order: OrderOut | None = None
    events: list[EventOut] = []
    messages: list[DemoMessageOut] = []
    calls: list[DemoCall] = []
    jobs: list[str] = []


class DemoStateOut(BaseModel):
    """Snapshot of the demo: orders, simulated Dropi and recent calls."""
    orders: list[OrderOut]
    dropi: list[DemoDropiOrderOut]
    phones: list[DemoPhoneOut]
    statuses: list[str]
    calls: list[DemoCall]
    last_sync: dict | None
    dropi_mode: Literal["demo", "hybrid"]


# --- helpers -------------------------------------------------------------------------------


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except DemoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _dropi_mode() -> str:
    return getattr(active_dropi_mcp(), "mode", "demo")


def _call(entry: dict[str, Any]) -> DemoCall:
    return DemoCall(
        seq=entry["seq"],
        at=entry.get("at", ""),
        tool=entry.get("tool", ""),
        args=entry.get("args") or {},
        summary=entry.get("summary", ""),
        ok=bool(entry.get("ok", True)),
        ms=int(entry.get("ms") or 0),
        simulated=bool(entry.get("simulated", True)),
    )


def _message(m: Message) -> DemoMessageOut:
    return DemoMessageOut(
        id=m.id,
        direction=m.direction.value,
        body=m.body,
        template=m.template,
        status=m.status,
        created_at=m.created_at,
    )


async def _demo_order(session: AsyncSession, order_id: int) -> Order:
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    order = (await session.execute(query)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="El pedido no existe")
    if order.shopify_id < DEMO_SHOPIFY_BASE:
        raise HTTPException(status_code=409, detail="Pedido real: la demo no lo toca")
    return order


class _Capture:
    """What one step changed: events, messages and Dropi calls newer than when it began."""

    def __init__(self, event_id: int, message_id: int, seq: int) -> None:
        self.event_id, self.message_id, self.seq = event_id, message_id, seq

    @classmethod
    async def begin(cls, session: AsyncSession) -> "_Capture":
        event_id = (await session.execute(select(func.max(OrderEvent.id)))).scalar() or 0
        message_id = (await session.execute(select(func.max(Message.id)))).scalar() or 0
        return cls(int(event_id), int(message_id), await DemoStore().current_seq())

    async def finish(
        self,
        session: AsyncSession,
        message: str,
        jobs: InlineJobs,
        order_id: int | None = None,
        ok: bool = True,
    ) -> DemoStepOut:
        await settle_messages(session)
        await session.commit()
        session.expire_all()
        order = None
        if order_id is not None:
            order = (
                await session.execute(
                    select(Order).where(Order.id == order_id).options(selectinload(Order.events))
                )
            ).scalar_one_or_none()
        events_query = select(OrderEvent).where(OrderEvent.id > self.event_id)
        if order is not None:
            events_query = events_query.where(OrderEvent.order_id == order.id)
        else:  # /run: everything that moved, demo orders only
            events_query = events_query.join(Order).where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
        events = (await session.execute(events_query.order_by(OrderEvent.id))).scalars().all()
        messages = (
            (
                await session.execute(
                    select(Message)
                    .where(Message.id > self.message_id, Message.phone.like("+573000000%"))
                    .order_by(Message.id)
                )
            )
            .scalars()
            .all()
        )
        calls = await DemoStore().calls_since(self.seq)
        return DemoStepOut(
            ok=ok,
            message=message,
            order=OrderOut.model_validate(order) if order is not None else None,
            events=[EventOut.model_validate(e) for e in events],
            messages=[_message(m) for m in messages],
            calls=[_call(c) for c in calls],
            jobs=list(jobs.ran),
        )


# --- routes --------------------------------------------------------------------------------


@router.get(
    "/info",
    response_model=DemoInfoOut,
    summary="Get demo mode info",
    responses={
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
    },
)
async def info(settings: Settings = Depends(get_settings)) -> DemoInfoOut:
    """Password hint, Dropi mode and whether Claude is configured; the login page reads it.

    Public. Answers 404 outside DEMO_MODE.
    """
    return DemoInfoOut(
        password_hint=settings.demo_password_hint,
        dropi_mode=_dropi_mode(),  # type: ignore[arg-type]
        claude=bool(settings.anthropic_api_key),
    )


@router.get(
    "/state",
    response_model=DemoStateOut,
    dependencies=AUTH,
    summary="Get demo state",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
    },
)
async def state(session: AsyncSession = Depends(get_session)) -> DemoStateOut:
    """Demo orders, simulated Dropi orders, demo phones and the latest simulated Dropi calls."""
    await settle_messages(session)  # delivered ticks show up without a click
    await session.commit()
    orders = (
        (
            await session.execute(
                select(Order)
                .where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
                .where(~Order.shopify_id.between(HISTORY_FIRST, HISTORY_LAST))
                .options(selectinload(Order.events))
                .order_by(Order.id.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    store = DemoStore()
    snapshot = await store.load()
    dropi = [
        DemoDropiOrderOut(
            dropi_id=rec["order_id"],
            status=rec["status"],
            customer_name=f"{rec['name']} {rec['surname']}".strip(),
            phone=rec["phone"],
            city=rec["city"],
            total=int(rec["total"]),
            tracking_code=rec.get("tracking_code"),
            carrier=rec.get("carrier"),
            shop_order_number=rec.get("shop_order_number", ""),
            novelty=rec.get("novelty", ""),
            updated_at=rec.get("updated_at", ""),
            next_status=NEXT.get(normalize(rec["status"])),
        )
        for rec in sorted(snapshot["orders"].values(), key=lambda r: -int(r["order_id"]))
        if int(rec["order_id"]) < HISTORY_BASE_ID  # not the carrier study's old orders
    ]
    seen: set[str] = set()
    phones: list[DemoPhoneOut] = []
    people = [(o.phone, o.customer_name) for o in orders if o.phone] + [
        (f"+57{c.phone}", c.name) for c in CUSTOMERS
    ]
    for phone, name in people:
        national = phone[-10:]
        if phone in seen or not national.startswith("3000000"):
            continue
        seen.add(phone)
        phones.append(DemoPhoneOut(phone=phone, name=name, profile=fingerprint_kind(national)))
    sync_row = await session.get(Setting, "last_status_sync")
    return DemoStateOut(
        orders=[OrderOut.model_validate(o) for o in orders],
        dropi=dropi,
        phones=phones,
        statuses=list(MENU),
        calls=[_call(c) for c in reversed(snapshot["log"][-30:])],
        last_sync=sync_row.value if sync_row else None,
        dropi_mode=_dropi_mode(),  # type: ignore[arg-type]
    )


@router.post(
    "/orders",
    response_model=DemoStepOut,
    status_code=201,
    dependencies=AUTH,
    summary="Create a demo store order",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
        422: {"description": "Unknown scenario or product"},
    },
)
async def new_order(
    body: NewOrderIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    """Run the production intake for a scenario (normal, riesgoso, faltan_datos, shopify_sube).

    Returns what changed: events, WhatsApp messages and Dropi MCP calls.
    """
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    with _errors():
        order = await create_store_order(
            session, settings, jobs, scenario=body.scenario, product=body.product
        )
    label = LABELS.get(order.status, order.status.value)
    return await capture.finish(
        session, f"Pedido {order.shopify_name} recibido de la tienda ({label})", jobs, order.id
    )


@router.post(
    "/inbound",
    response_model=DemoStepOut,
    dependencies=AUTH,
    summary="Simulate a customer message",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
        409: {"description": "Not a demo phone, or the order is real"},
        422: {"description": "Order or phone missing"},
    },
)
async def inbound(
    body: InboundIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    """Deliver a message from a demo phone (3000000xxx) through the real inbound handler.

    Queued jobs run inline; returns what changed.
    """
    if body.order_id is None and not (body.phone or "").strip():
        raise HTTPException(status_code=422, detail="indica el pedido o el teléfono")
    if body.order_id is not None:
        order = await _demo_order(session, body.order_id)
        phone = order.phone or ""
    else:
        phone = normalize_phone(body.phone) or ""
    if not phone.startswith("+573000000"):
        raise HTTPException(
            status_code=409, detail="Solo se simulan teléfonos de la demo (3000000xxx)"
        )
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    result = await customer_says(session, settings, jobs, queue, phone, body.text)
    order_id = result.order.id if result.order else None
    if result.ack == "confirm":
        message = f"El cliente confirmó el pedido {result.order.shopify_name}"  # type: ignore[union-attr]
    elif result.ack == "cancel":
        message = f"El cliente canceló el pedido {result.order.shopify_name}"  # type: ignore[union-attr]
    elif result.order is None:
        message = "El mensaje llegó, pero ese cliente no tiene un pedido abierto"
    else:
        message = f"El cliente escribió: «{body.text[:60]}»"
    return await capture.finish(session, message, jobs, order_id)


@router.post(
    "/orders/{order_id}/dropi",
    response_model=DemoStepOut,
    dependencies=AUTH,
    summary="Advance a demo order in Dropi",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off, or the order does not exist"},
        409: {"description": "Real order, not yet in Dropi, or no next status"},
        422: {"description": "Unknown Dropi status"},
    },
)
async def dropi_advance(
    order_id: RowId,
    body: DropiAdvanceIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    """Move the simulated Dropi order to the next (or the given) status and apply the sync.

    Returns what changed.
    """
    await _demo_order(session, order_id)
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    with _errors():
        applied = await advance_dropi(session, jobs, order_id, body.status, body.novelty)
    session.expire_all()
    order = await _demo_order(session, order_id)
    label = LABELS.get(order.status, order.status.value).capitalize()
    return await capture.finish(session, f"Dropi: {applied} → {label}", jobs, order_id)


@router.post(
    "/run",
    response_model=DemoStepOut,
    dependencies=AUTH,
    summary="Run a demo job",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
        422: {"description": "Unknown job"},
    },
)
async def run(
    body: RunIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    """Run dispatch, sync or sweep inline and return every event that moved."""
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    with _errors():
        message = await run_job(jobs, body.job)
    return await capture.finish(session, message, jobs, None)


@router.post(
    "/scenarios",
    response_model=DemoStepOut,
    dependencies=AUTH,
    include_in_schema=False,  # keeps the documented API (docs/openapi.json) as it is
    summary="Run a demo scenario for a newer feature",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
        422: {"description": "Unknown scenario"},
    },
)
async def scenario(
    body: ScenarioIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    """Set up the outside world for one newer feature (Dropi refusing an order, an unknown
    city, size and color, a natural yes, an unanswered novelty or message, a broken
    integration) and run the real TuyOS code against it.

    Returns what changed: events, WhatsApp messages and Dropi MCP calls.
    """
    capture = await _Capture.begin(session)
    with _errors():
        result, jobs = await run_scenario(session, settings, queue, body.key)
    return await capture.finish(session, result.message, jobs, result.order_id, ok=result.ok)


@router.post(
    "/reset",
    dependencies=AUTH,
    summary="Reset demo data",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "DEMO_MODE is off: the demo API does not exist"},
        409: {"description": "Real orders present: nothing is deleted"},
    },
)
async def reset(
    session: AsyncSession = Depends(get_session), queue: JobQueue = Depends(get_queue)
) -> dict[str, Any]:
    """Delete the demo data and reseed the sample orders.

    Refuses when real orders exist in the database.
    """
    with _errors():
        await reset_demo(session)
    result = await seed(queue)
    return {"ok": True, "orders": result["created"]}

