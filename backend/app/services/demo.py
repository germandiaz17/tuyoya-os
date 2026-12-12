"""Demo mode orchestration: fictitious store orders, a simulated customer and a simulated Dropi,
all driven through the real TuyOS functions (upsert_from_shopify, review, risk.assess,
send_confirmation, handle_inbound, dispatch_confirmed, apply_shipment, sync_shipments, ...).

Nothing here writes `order.status`: every state is reached by the same code production runs.
Used by the Demo panel (app/api/demo.py) and the seed (app/services/demo_seed.py).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import CarrierOutcome, Message, Order, Product, Setting, Task
from app.queue import JobQueue
from app.services.alerts import clear_alert
from app.services.conversations import InboundResult, handle_inbound
from app.services.demo_dropi import (
    MENU,
    NEXT,
    DemoStore,
    is_demo_dropi_id,
    shopify_upload,
)
from app.services.demo_whatsapp import mark_read
from app.services.dropi_status import INFORMATIONAL, classify, normalize
from app.services.orders import upsert_from_shopify
from app.services.shopify import normalize_phone, parse_order
from app.services.templates import CONFIRM_BUTTONS
from app.services.whatsapp import InboundMessage

log = logging.getLogger(__name__)

DEMO_SHOPIFY_BASE = 990_000_000_000_000
DEMO_TAG = "tuyos-demo"
# Past sales seeded for Métricas (#8001-#8999): demo orders, but not part of the guion or its state.
HISTORY_FIRST = DEMO_SHOPIFY_BASE + 8001
HISTORY_LAST = DEMO_SHOPIFY_BASE + 8999
MIN_LIVE_NUMBER = 9101
DEMO_SETTING_KEYS = (
    "demo_dropi", "demo_seed", "demo_board", "last_sweep", "last_status_sync",
    "carrier_synced_at",
)
DEMO_PHONE_LIKE = "+573000000%"

SCENARIOS = ("normal", "riesgoso", "faltan_datos", "shopify_sube")

PRODUCTS: dict[str, tuple[str, int]] = {
    "candela": ("Candela aromática 300 ml + regalo", 74900),
    "bloom": ("Lámpara Bloom", 99900),
    "olla": ("Olla freidora de aire 4.5 L", 189900),
    "polo": ("Polo Piqué Premium", 79900),
}
# Shopify variant (title, SKU = Dropi variation id) of the variable product, for the
# "Talla y color" scenario: TuyOS reads the SKU of "polo" as Dropi's variation id.
POLO_VARIANT = ("M / Verde Militar", "5001202")


class DemoError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def is_demo_order(order: Order) -> bool:
    return order.shopify_id >= DEMO_SHOPIFY_BASE


@dataclass(frozen=True, slots=True)
class DemoCustomer:
    name: str
    phone: str  # national, 10 digits
    department: str
    city: str
    address1: str
    address2: str = ""


# Customers for orders created from the panel (the seed has its own, 3000000101-110).
CUSTOMERS: list[DemoCustomer] = [
    DemoCustomer("Camila Torres Vargas", "3000000201", "Bogotá D.C.", "Bogotá",
                 "Calle 72 # 10-34", "Barrio Chapinero Alto"),
    DemoCustomer("Santiago Ramírez Cano", "3000000202", "Antioquia", "Medellín",
                 "Carrera 43A # 14-50", "Barrio El Poblado"),
    DemoCustomer("Valentina Ospina Ruiz", "3000000203", "Valle del Cauca", "Cali",
                 "Avenida 6N # 23-45", "Barrio Granada"),
    DemoCustomer("Mateo Quintero Soto", "3000000204", "Atlántico", "Barranquilla",
                 "Calle 84 # 51B-20", "Barrio El Prado"),
    DemoCustomer("Daniela Cárdenas Mejía", "3000000205", "Santander", "Bucaramanga",
                 "Carrera 27 # 45-18", "Barrio Cabecera"),
    DemoCustomer("Julián Arango Pineda", "3000000206", "Antioquia", "Bello",
                 "Calle 52 # 48-15", "Barrio Niquía"),
    DemoCustomer("Sofía Medina Ríos", "3000000207", "Meta", "Villavicencio",
                 "Carrera 33 # 38-60", "Barrio Barzal"),
    DemoCustomer("Nicolás Vargas Lozano", "3000000208", "Cundinamarca", "Soacha",
                 "Calle 13 # 7-22", "Barrio San Mateo"),
    DemoCustomer("Isabella Duarte Mora", "3000000209", "Cundinamarca", "Fusagasugá",
                 "Carrera 6 # 12-40", "Barrio Centro"),
    DemoCustomer("Sebastián Peña Gil", "3000000210", "Bogotá D.C.", "Bogotá",
                 "Carrera 15 # 85-20", "Barrio Chicó"),
    DemoCustomer("Luisa Fernanda Zapata", "3000000211", "Antioquia", "Medellín",
                 "Calle 10 # 40-25", "Barrio Manila"),
    DemoCustomer("Andrés Felipe Cortés", "3000000212", "Valle del Cauca", "Cali",
                 "Carrera 100 # 14-60", "Barrio Ciudad Jardín"),
]
# Buyers with a bad Dropi fingerprint (phones 30000009xx): rule R3 holds their orders.
RISKY_CUSTOMERS: list[DemoCustomer] = [
    DemoCustomer("Brayan Cuesta Mena", "3000000901", "Valle del Cauca", "Cali",
                 "Calle 5 # 38-20", "Barrio San Fernando"),
    DemoCustomer("Yeison Valencia Rúa", "3000000902", "Antioquia", "Medellín",
                 "Carrera 70 # 44-18", "Barrio Laureles"),
]


# --- jobs run inline ---------------------------------------------------------------------


class InlineJobs:
    """Stands in for the arq pool (`ctx["redis"]`): runs a job right away, in this process, so a
    click in the panel shows its whole effect. Deferred jobs go to the real queue (or are
    dropped when there is none)."""

    MAX_DEPTH = 10

    def __init__(self, queue: JobQueue | None = None) -> None:
        self.queue = queue
        self.ran: list[str] = []
        self._seen: set[str] = set()
        self._depth = 0

    def ctx(self) -> dict[str, Any]:
        return {"redis": self}

    async def enqueue_job(
        self,
        function: str,
        *args: Any,
        _job_id: str | None = None,
        _defer_until: datetime | None = None,
        _defer_by: Any = None,
        **_: Any,
    ) -> None:
        if _job_id:
            if _job_id in self._seen:
                return
            self._seen.add(_job_id)
        if _defer_until is not None or _defer_by is not None:
            if self.queue is not None:
                await self.queue.enqueue(
                    function, *args, job_id=_job_id, defer_seconds=_seconds(_defer_until, _defer_by)
                )
            return
        if self._depth >= self.MAX_DEPTH:
            return
        from app import worker

        self._depth += 1
        try:
            await getattr(worker, function)(self.ctx(), *args)
        finally:
            self._depth -= 1
        self.ran.append(function)


def _seconds(until: datetime | None, by: Any) -> int:
    if until is not None:
        moment = until if until.tzinfo else until.replace(tzinfo=UTC)
        return max(0, int((moment - datetime.now(UTC)).total_seconds()))
    if isinstance(by, timedelta):
        return max(0, int(by.total_seconds()))
    return max(0, int(by or 0))


# --- store orders --------------------------------------------------------------------------


def store_payload(
    number: int,
    customer: DemoCustomer,
    product: str,
    with_barrio: bool = True,
    variant: tuple[str, str] | None = None,
) -> dict[str, Any]:
    title, price = PRODUCTS[product]
    first, _, last = customer.name.partition(" ")
    phone = f"+57{customer.phone}"
    return {
        "id": DEMO_SHOPIFY_BASE + number,
        "name": f"#{number}",
        "order_number": number,
        "tags": DEMO_TAG,
        "tuyos_demo": True,
        "phone": phone,
        "currency": "COP",
        "total_price": f"{price}.00",
        "shipping_address": {
            "name": customer.name,
            "first_name": first,
            "last_name": last,
            "phone": phone,
            "province": customer.department,
            "city": customer.city,
            "address1": customer.address1,
            "address2": customer.address2 if with_barrio else "",
        },
        "line_items": [_line(title, price, variant)],
        "note_attributes": [],
    }


def _line(title: str, price: int, variant: tuple[str, str] | None) -> dict[str, Any]:
    line: dict[str, Any] = {"title": title, "quantity": 1, "price": f"{price}.00", "sku": ""}
    if variant:
        line["variant_title"], line["sku"] = variant
    return line


async def next_number(session: AsyncSession) -> int:
    highest = (
        await session.execute(
            select(func.max(Order.shopify_id)).where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
        )
    ).scalar()
    return max(MIN_LIVE_NUMBER, (int(highest) - DEMO_SHOPIFY_BASE + 1) if highest else 0)


async def _free_customer(session: AsyncSession, pool: list[DemoCustomer], number: int):
    """A customer without an order yet (the same phone twice would look like a duplicate)."""
    used = set(
        (
            await session.execute(
                select(Order.phone).where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
            )
        ).scalars()
    )
    free = [c for c in pool if f"+57{c.phone}" not in used]
    return free[0] if free else pool[number % len(pool)]


async def create_store_order(
    session: AsyncSession,
    settings: Settings,
    jobs: InlineJobs,
    scenario: str = "normal",
    product: str = "candela",
    number: int | None = None,
    customer: DemoCustomer | None = None,
    variant: tuple[str, str] | None = None,
) -> Order:
    """A Shopify order arrives: same path as the webhook, then the worker jobs run inline."""
    if scenario not in SCENARIOS:
        raise DemoError(422, f"Escenario desconocido: {scenario}")
    if product not in PRODUCTS:
        raise DemoError(422, f"Producto desconocido: {product}")
    number = number or await next_number(session)
    if customer is None:
        pool = RISKY_CUSTOMERS if scenario == "riesgoso" else CUSTOMERS
        customer = await _free_customer(session, pool, number)
    payload = store_payload(
        number, customer, product, with_barrio=scenario != "faltan_datos", variant=variant
    )
    order, created = await upsert_from_shopify(
        session, parse_order(payload), payload, settings.test_tags
    )
    await session.commit()
    order_id = order.id
    if scenario == "shopify_sube":
        # Dropi's Shopify app uploads the order on its own, before TuyOS looks for it.
        await shopify_upload(DemoStore(), order, settings)
    if created:
        await jobs.enqueue_job(
            "process_new_order", order_id, _job_id=f"process_new_order:{order_id}"
        )
    session.expire_all()
    return await _load(session, order_id)


async def _load(session: AsyncSession, order_id: int) -> Order:
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
    return (await session.execute(query)).scalar_one()


# --- the customer ---------------------------------------------------------------------------


async def customer_says(
    session: AsyncSession,
    settings: Settings,
    jobs: InlineJobs,
    queue: JobQueue | None,
    phone: str,
    text: str,
) -> InboundResult:
    """The simulated customer writes: the same path as Meta's webhook."""
    e164 = normalize_phone(phone) or phone
    inbound = InboundMessage(
        wamid=f"wamid.DEMO.in.{uuid.uuid4().hex}",
        phone=e164,
        text=text,
        kind="button" if text in CONFIRM_BUTTONS else "text",
    )
    result = await handle_inbound(session, inbound)
    await session.commit()
    await mark_read(session, e164)  # the shop's messages were seen by the time they answer
    await session.commit()
    if result.ack and result.order:
        await jobs.enqueue_job(
            "send_ack",
            result.order.id,
            result.ack,
            _job_id=f"send_ack:{result.order.id}:{result.ack}:{uuid.uuid4().hex[:8]}",
        )
    if result.needs_reply and result.order and result.message and queue is not None:
        await queue.enqueue(
            "answer_customer",
            result.order.id,
            result.message.id,
            job_id=f"answer_customer:{result.message.id}",
            defer_seconds=settings.reply_debounce_seconds,
        )
    return result


# --- Dropi ----------------------------------------------------------------------------------


async def advance_dropi(
    session: AsyncSession,
    jobs: InlineJobs,
    order_id: int,
    status: str | None = None,
    novelty: str = "",
) -> str:
    """Move the simulated Dropi order to another status, then run the sync that copies it into
    TuyOS. Returns the status applied (Dropi's own text)."""
    order = await session.get(Order, order_id)
    if order is None:
        raise DemoError(404, "El pedido no existe")
    if not is_demo_order(order):
        raise DemoError(409, "Pedido de Dropi real: la demo no lo toca")
    if not order.dropi_order_id:
        raise DemoError(409, "Este pedido aún no está en Dropi: usa «Enviar a Dropi»")
    if not is_demo_dropi_id(order.dropi_order_id):
        raise DemoError(409, "Pedido de Dropi real: la demo no lo toca")
    store = DemoStore()
    record = await store.get(order.dropi_order_id)
    if record is None:
        raise DemoError(409, "Ese pedido no existe en el Dropi simulado (¿reiniciaste la demo?)")
    if status is None or not status.strip():
        applied = NEXT.get(normalize(record["status"]))
        if applied is None:
            raise DemoError(409, f"Desde {record['status']} no hay un siguiente estado en Dropi")
    else:
        applied = normalize(status)
        if applied not in MENU and classify(applied) is None and applied not in INFORMATIONAL:
            raise DemoError(422, f"Estado de Dropi desconocido: {status.strip()[:60]}")
    await store.set_status(order.dropi_order_id, applied, novelty.strip()[:120])
    await jobs.enqueue_job("sync_statuses", _job_id=f"demo:sync:{uuid.uuid4().hex}")
    return applied


async def run_job(jobs: InlineJobs, job: str) -> str:
    """Run one of the worker's periodic jobs now. Returns a short result for the toast."""
    from app import worker

    if job == "dispatch":
        done = await worker.dispatch_confirmed(jobs.ctx())
        return f"{done} pedido(s) creados o vinculados en Dropi"
    if job == "sync":
        result = await worker.sync_statuses(jobs.ctx())
        return "Estados sincronizados con Dropi" if result == "ok" else f"Sync: {result}"
    if job == "sweep":
        result = await worker.sweep_shipments(jobs.ctx())
        return "Barrido de envíos terminado" if result == "ok" else f"Barrido: {result}"
    raise DemoError(422, f"Tarea desconocida: {job}")


# --- reset ----------------------------------------------------------------------------------


async def reset_demo(session: AsyncSession) -> int:
    """Delete the demo orders (with their events and messages) and the simulated Dropi.
    Refuses when the database holds real orders. Returns how many orders were deleted."""
    real = (
        await session.execute(select(Order.id).where(Order.shopify_id < DEMO_SHOPIFY_BASE).limit(1))
    ).first()
    if real is not None:
        raise DemoError(409, "Hay pedidos reales en esta base: no borro nada")
    await clear_board(session)
    query = (
        select(Order)
        .where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
        .options(selectinload(Order.events), selectinload(Order.messages))
    )
    orders = list((await session.execute(query)).scalars())
    for order in orders:
        await session.delete(order)
    await session.flush()
    await session.execute(
        delete(Message).where(Message.order_id.is_(None), Message.phone.like(DEMO_PHONE_LIKE))
    )
    await session.execute(delete(Setting).where(Setting.key.in_(DEMO_SETTING_KEYS)))
    await session.execute(delete(CarrierOutcome))
    await session.commit()
    await clear_alert("assistant")  # the simulated "Sin crédito" banner, if it was on
    return len(orders)


async def clear_board(session: AsyncSession) -> int:
    """Delete the demo tasks (and the demo products no other task uses) of the Tablero."""
    row = await session.get(Setting, "demo_board")
    ids = list((row.value or {}).get("tasks", [])) if row else []
    names = list((row.value or {}).get("products", [])) if row else []
    if ids:
        await session.execute(delete(Task).where(Task.id.in_(ids)))
    for name in names:
        used = (
            await session.execute(select(Task.id).join(Product).where(Product.name == name))
        ).first()
        if used is None:
            await session.execute(delete(Product).where(Product.name == name))
    await session.flush()
    return len(ids)
