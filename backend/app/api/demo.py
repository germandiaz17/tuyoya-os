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
from app.auth import require_auth
from app.config import Settings, get_settings
from app.db import get_session
from app.models import Message, Order, OrderEvent, OrderStatus, Setting
from app.queue import JobQueue, get_queue
from app.services.demo import (
    CUSTOMERS,
    DEMO_SHOPIFY_BASE,
    DemoError,
    InlineJobs,
    advance_dropi,
    create_store_order,
    customer_says,
    reset_demo,
    run_job,
)
from app.services.demo_dropi import MENU, NEXT, DemoStore, fingerprint_kind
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
    demo: Literal[True] = True
    password_hint: str | None
    dropi_mode: Literal["demo", "hybrid"]
    whatsapp: str = "simulado"
    shopify: str = "simulado"
    claude: bool


class NewOrderIn(BaseModel):
    scenario: Literal["normal", "riesgoso", "faltan_datos", "shopify_sube"] = "normal"
    product: Literal["candela", "bloom", "olla"] = "candela"


class InboundIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    order_id: int | None = None
    phone: str | None = None


class DropiAdvanceIn(BaseModel):
    status: str | None = None
    novelty: str = Field(default="", max_length=120)


class RunIn(BaseModel):
    job: Literal["dispatch", "sync", "sweep"]


class DemoCall(BaseModel):
    seq: int
    at: str
    tool: str
    args: dict
    summary: str
    ok: bool
    ms: int
    simulated: bool


class DemoMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    direction: Literal["inbound", "outbound"]
    body: str
    template: str | None
    status: str
    created_at: datetime


class DemoDropiOrderOut(BaseModel):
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
    phone: str
    name: str
    profile: Literal["segura", "riesgosa", "sin_huella"]


class DemoStepOut(BaseModel):
    ok: bool = True
    message: str
    order: OrderOut | None = None
    events: list[EventOut] = []
    messages: list[DemoMessageOut] = []
    calls: list[DemoCall] = []
    jobs: list[str] = []


class DemoStateOut(BaseModel):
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


@router.get("/info", response_model=DemoInfoOut)
async def info(settings: Settings = Depends(get_settings)) -> DemoInfoOut:
    return DemoInfoOut(
        password_hint=settings.demo_password_hint,
        dropi_mode=_dropi_mode(),  # type: ignore[arg-type]
        claude=bool(settings.anthropic_api_key),
    )


@router.get("/state", response_model=DemoStateOut, dependencies=AUTH)
async def state(session: AsyncSession = Depends(get_session)) -> DemoStateOut:
    await settle_messages(session)  # delivered ticks show up without a click
    await session.commit()
    orders = (
        (
            await session.execute(
                select(Order)
                .where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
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


@router.post("/orders", response_model=DemoStepOut, status_code=201, dependencies=AUTH)
async def new_order(
    body: NewOrderIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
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


@router.post("/inbound", response_model=DemoStepOut, dependencies=AUTH)
async def inbound(
    body: InboundIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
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


@router.post("/orders/{order_id}/dropi", response_model=DemoStepOut, dependencies=AUTH)
async def dropi_advance(
    order_id: int,
    body: DropiAdvanceIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    await _demo_order(session, order_id)
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    with _errors():
        applied = await advance_dropi(session, jobs, order_id, body.status, body.novelty)
    session.expire_all()
    order = await _demo_order(session, order_id)
    label = LABELS.get(order.status, order.status.value).capitalize()
    return await capture.finish(session, f"Dropi: {applied} → {label}", jobs, order_id)


@router.post("/run", response_model=DemoStepOut, dependencies=AUTH)
async def run(
    body: RunIn,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> DemoStepOut:
    capture = await _Capture.begin(session)
    jobs = InlineJobs(queue)
    with _errors():
        message = await run_job(jobs, body.job)
    return await capture.finish(session, message, jobs, None)


@router.post("/reset", dependencies=AUTH)
async def reset(
    session: AsyncSession = Depends(get_session), queue: JobQueue = Depends(get_queue)
) -> dict[str, Any]:
    with _errors():
        await reset_demo(session)
    result = await seed(queue)
    return {"ok": True, "orders": result["created"]}

