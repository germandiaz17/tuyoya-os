"""Demo mode seed: ten orders in ten different states, reached by running the REAL flow
(upsert_from_shopify, review, risk, WhatsApp confirmation, the customer's answer, dispatch to
Dropi through the MCP session, Dropi status changes and the sync). No status is written by hand.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.models import Order, OrderEvent, OrderStatus, Setting
from app.queue import JobQueue, get_queue
from app.services.board import OWNER, add_comment, create_task, update_task
from app.services.demo import (
    DEMO_SHOPIFY_BASE,
    HISTORY_FIRST,
    HISTORY_LAST,
    DemoCustomer,
    InlineJobs,
    advance_dropi,
    create_store_order,
    customer_says,
    run_job,
)
from app.services.demo_dropi import HISTORY_BASE_ID
from app.services.demo_whatsapp import settle_messages

log = logging.getLogger(__name__)

SEED_KEY = "demo_seed"
CONFIRM = "Sí, confirmo"
NOVELTY_REPLY = "Sí, mañana estoy en casa toda la tarde"


@dataclass(frozen=True, slots=True)
class SeedOrder:
    number: int
    customer: DemoCustomer
    product: str
    scenario: str = "normal"
    confirms: bool = False  # the customer taps "Sí, confirmo"
    path: tuple[str, ...] = ()  # Dropi statuses, one sync after each
    novelty: str = ""  # novelty text sent with the last status
    late: bool = False  # created after the others (the duplicate)


def _c(name: str, phone: str, dept: str, city: str, a1: str, a2: str = "") -> DemoCustomer:
    return DemoCustomer(name, phone, dept, city, a1, a2)


MARCELA = _c("Marcela Torres Díaz", "3000000105", "Atlántico", "Barranquilla",
             "Calle 76 # 54-30", "Barrio El Prado")

SEED: list[SeedOrder] = [
    SeedOrder(9001, _c("Laura Gómez Ruiz", "3000000101", "Bogotá D.C.", "Bogotá",
                       "Carrera 15 # 85-20", "Barrio Chicó"), "candela"),
    SeedOrder(9002, _c("Andrés Pérez Mora", "3000000102", "Antioquia", "Medellín",
                       "Calle 10 # 40-25"), "bloom", scenario="faltan_datos"),
    SeedOrder(9003, _c("Carolina Ríos Peña", "3000000103", "Valle del Cauca", "Cali",
                       "Avenida 6N # 23-45", "Barrio Granada"), "olla", confirms=True),
    SeedOrder(9004, _c("Jorge Castillo Vega", "3000000104", "Santander", "Bucaramanga",
                       "Carrera 27 # 45-18", "Barrio Cabecera"), "candela", confirms=True),
    SeedOrder(9005, MARCELA, "bloom", confirms=True, path=("GUIA GENERADA", "EN TRANSITO")),
    SeedOrder(9006, _c("Diana Herrera Castro", "3000000106", "Antioquia", "Bello",
                       "Calle 52 # 48-15", "Barrio Niquía"), "candela", confirms=True,
              path=("GUIA GENERADA", "EN TRANSITO", "NOVEDAD"), novelty="Dirección no encontrada"),
    SeedOrder(9007, _c("Felipe Rojas León", "3000000107", "Meta", "Villavicencio",
                       "Carrera 33 # 38-60", "Barrio Barzal"), "olla", confirms=True,
              path=("GUIA GENERADA", "EN TRANSITO", "PARA RECLAMAR EN OFICINA")),
    SeedOrder(9008, _c("Paola Méndez Silva", "3000000108", "Cundinamarca", "Soacha",
                       "Calle 13 # 7-22", "Barrio San Mateo"), "bloom", confirms=True,
              path=("GUIA GENERADA", "EN TRANSITO", "EN REPARTO", "ENTREGADO")),
    SeedOrder(9009, MARCELA, "bloom", confirms=True, late=True),
    SeedOrder(9010, _c("Ricardo Gil Ortiz", "3000000110", "Cundinamarca", "Fusagasugá",
                       "Carrera 6 # 12-40", "Barrio Centro"), "candela", scenario="shopify_sube",
              confirms=True),
]


@dataclass(frozen=True, slots=True)
class SeedTask:
    title: str
    description: str
    department: str
    assignee: str
    status: str
    gate: int = 0
    product: str = ""
    deliverable: str = ""
    comment: str = ""


BOARD: list[SeedTask] = [
    SeedTask(
        "Cotizar un segundo proveedor de polos piqué",
        "Comparar costo por unidad, tallas y tiempo de despacho con el proveedor actual.",
        "Producto", "Cazador de productos", "todo", gate=1, product="Polo Piqué Premium",
    ),
    SeedTask(
        "Guiones de 3 anuncios para la candela aromática",
        "Tres ganchos distintos (regalo, ambiente, oferta) para video vertical de 20 s.",
        "Creativos", "Estratega y copy", "doing", gate=2, product="Candela aromática",
        comment="Ya tengo los dos primeros guiones; falta el de oferta.",
    ),
    SeedTask(
        "Resolver las novedades de dirección de la semana",
        "Llamar o escribir a los clientes con novedad «Dirección no encontrada» y reofrecer.",
        "Operación", "Agente de excepciones", "doing",
        comment="Dos clientes ya respondieron; falta uno sin contestar.",
    ),
    SeedTask(
        "Campaña de prueba Meta: Lámpara Bloom a $20.000 diarios",
        "Una campaña sin CBO, un conjunto y tres anuncios. Espera tu aprobación del presupuesto.",
        "Medios", "Media buyer", "review", gate=3, product="Lámpara Bloom",
        deliverable="vault/campanas/bloom-prueba-1.md",
        comment="Lista para aprobar: estructura y presupuesto en el entregable.",
    ),
    SeedTask(
        "Página de producto de la olla freidora con prueba social",
        "Reseñas, preguntas frecuentes y bloque de contraentrega.",
        "Tienda", "Constructor de tienda y CRO", "done", product="Olla freidora de aire",
        deliverable="vault/tienda/olla-freidora.md",
        comment="Publicada; la conversión subió frente a la versión anterior.",
    ),
    SeedTask(
        "Reporte diario de utilidad y caja",
        "Pedidos entregados, devoluciones, fletes y utilidad del día.",
        "Finanzas", "Controller", "done",
        deliverable="vault/reportes/utilidad-diaria.md",
    ),
]


async def seed_board() -> int:
    """Put the demo tasks on the Tablero (idempotent: a `demo_board` setting remembers them).
    Uses the board service, the same one the panel and the agents use."""
    async with _factory()() as session:
        if await session.get(Setting, "demo_board") is not None:
            return 0
        ids: list[int] = []
        for spec in BOARD:
            task = await create_task(
                session, spec.assignee, spec.title, spec.description, spec.department,
                spec.assignee, spec.gate, spec.product,
            )
            ids.append(task.id)
            if spec.deliverable:
                task.deliverable = spec.deliverable
            if spec.status != "todo":
                # Gated tasks are closed by the owner; agents leave them in review.
                author = OWNER if spec.status == "done" else spec.assignee
                await update_task(session, task, author, status=spec.status)
            await add_comment(session, task, spec.assignee, spec.comment)
        products = sorted({s.product for s in BOARD if s.product})
        session.add(Setting(key="demo_board", value={"tasks": ids, "products": products}))
        await session.commit()
        return len(ids)


class _SafeQueue:
    """The seed must not die because Redis is not up yet: deferred jobs are best effort."""

    def __init__(self, queue: JobQueue | None) -> None:
        self._queue = queue

    async def enqueue(self, function, *args, job_id=None, defer_seconds=None) -> None:
        if self._queue is None:
            return
        try:
            await self._queue.enqueue(function, *args, job_id=job_id, defer_seconds=defer_seconds)
        except Exception:  # noqa: BLE001
            log.warning("demo seed: could not queue %s (is Redis up?)", function)


# Seven days of supplier-stock readings, every 3 h, ending at what the simulated Dropi reports
# (demo_dropi.DEMO_STOCK): (product id, variation id, label, stock now, units lost per day).
STOCK_SEED: list[tuple[str, int, int | None, str, int, int]] = [
    ("candela", 2106565, None, "CANDELA 300 ML + REGALO", 90282, 400),
    ("bloom", 2133430, None, "LAMPARA BLOOM", 520, 40),
    ("olla freidora", 1893918, None, "OLLA FREIDORA DE AIRE 4.5 L", 84, 30),
    ("polo", 2293984, 5001201, "S / Negro", 300, 8),
    ("polo", 2293984, 5001202, "M / Verde Militar", 250, 6),
    ("polo", 2293984, 5001203, "L / Verde Militar", 40, 10),
    ("polo", 2293984, 5001204, "L / Negro", 200, 4),
]


async def seed_stock(now: datetime | None = None) -> int:
    """Seven days of stock readings so the thermometer shows variety (idempotent)."""
    from app.models import StockSnapshot

    now = now or datetime.now(UTC)
    async with _factory()() as session:
        if (await session.execute(select(StockSnapshot.id).limit(1))).first():
            return 0
        steps = 7 * 8
        rows = 0
        polo_total: dict[int, int] = {}
        for key, pid, vid, label, end, per_day in STOCK_SEED:
            for i in range(steps + 1):
                left = steps - i  # readings still to come
                stock = round(end + per_day * left / 8)
                moment = now - timedelta(hours=3 * left)
                if vid is not None:
                    polo_total[i] = polo_total.get(i, 0) + stock
                session.add(StockSnapshot(
                    product_key=key, dropi_product_id=pid, variation_id=vid, label=label,
                    stock=stock, taken_at=moment,
                ))
                rows += 1
        for i, total in polo_total.items():  # the polo's own row is the sum of its sizes
            session.add(StockSnapshot(
                product_key="polo", dropi_product_id=2293984, variation_id=None,
                label="POLO PIQUE PREMIUM", stock=total,
                taken_at=now - timedelta(hours=3 * (steps - i)),
            ))
            rows += 1
        await session.commit()
        return rows


# Fourteen days of Meta spend for the demo: (campaign id, name, spend per day, impressions per day).
# "Aspiradora" matches no product on purpose, so the page shows unassigned spend.
AD_SEED: list[tuple[str, str, int, int]] = [
    ("120000000000001", "CAMPAÑA - CREMA CANDELA", 42000, 9800),
    ("120000000000002", "CAMPAÑA_BLOOM_demo", 30000, 7200),
    ("120000000000003", "OLLA_FREIDORA", 24000, 5600),
    ("120000000000004", "C01 · Lanzamiento · Aspiradora", 12000, 3000),
]


async def seed_ad_spend(now: datetime | None = None) -> int:
    """Fourteen days of ad spend per demo campaign (idempotent), so the Métricas page shows
    real-looking numbers offline. Numbers vary by day with a fixed pattern (no randomness)."""
    from app.models import AdSpendDaily
    from app.services.meta_ads import SYNCED_KEY, today_bogota

    now = now or datetime.now(UTC)
    today = today_bogota(now)
    async with _factory()() as session:
        if (await session.execute(select(AdSpendDaily.id).limit(1))).first():
            return 0
        rows = 0
        for n, (cid, name, spend, impressions) in enumerate(AD_SEED):
            for back in range(14):
                factor = 0.8 + 0.1 * ((back * 3 + n) % 5)  # 0.8 .. 1.2
                shown = round(impressions * factor)
                links = round(shown * 0.018)
                purchases = round(links * 0.03)
                session.add(AdSpendDaily(
                    day=today - timedelta(days=back), campaign_id=cid, campaign_name=name,
                    spend=round(spend * factor), impressions=shown, reach=round(shown * 0.7),
                    clicks=round(shown * 0.03), link_clicks=links,
                    landing_views=round(links * 0.8), checkouts=round(links * 0.12),
                    meta_purchases=purchases, meta_purchase_value=purchases * 70000,
                    synced_at=now,
                ))
                rows += 1
        if await session.get(Setting, SYNCED_KEY) is None:
            session.add(Setting(key=SYNCED_KEY, value={"at": now.isoformat()}))
        await session.commit()
        return rows


# Two weeks of past sales, so Métricas and "Hoy en números" read like a running store: about
# seven orders a day across the products with ads, most delivered, some returned, the last days
# still on the road. Fixed patterns, no randomness. Numbers 8001+ stay below the live demo orders.
HISTORY_NUMBER = 8000
HISTORY_DAYS = 14
HISTORY_NAMES = (
    "Laura Gómez", "Andrea Ruiz", "Paola Castro", "Diana Rojas", "Natalia Vargas", "Carolina Díaz",
    "Juliana Moreno", "Valentina Ortiz", "Sandra López", "Mónica Herrera", "Camila Pardo",
    "Luisa Mejía", "Tatiana Rincón", "Johana Cárdenas", "Liliana Suárez", "Marcela Peña",
)
HISTORY_PLACES = (
    ("Bogotá D.C.", "BOGOTA"), ("Antioquia", "MEDELLIN"), ("Valle del Cauca", "CALI"),
    ("Atlántico", "BARRANQUILLA"), ("Santander", "BUCARAMANGA"), ("Meta", "VILLAVICENCIO"),
    ("Risaralda", "PEREIRA"), ("Tolima", "IBAGUE"),
)
HISTORY_PRODUCTS = ("candela", "candela", "bloom", "candela", "olla", "bloom", "candela")
HISTORY_CARRIERS = ("ENVIA", "ENVIA", "INTERRAPIDISIMO", "COORDINADORA", "ENVIA")
HISTORY_COUNT = sum(5 + (back * 7) % 4 for back in range(1, HISTORY_DAYS + 1))


def history_orders(now: datetime) -> list[dict]:
    """The past orders as plain dicts (number, status, created_at, product, place, ...)."""
    from app.services.demo import PRODUCTS

    rows = []
    n = 0
    for back in range(HISTORY_DAYS, 0, -1):
        for k in range(5 + (back * 7) % 4):  # 5 to 8 a day
            n += 1
            product = HISTORY_PRODUCTS[(n + back) % len(HISTORY_PRODUCTS)]
            title, price = PRODUCTS[product]
            units = 2 if n % 6 == 0 else 1
            if back <= 2:
                status = OrderStatus.IN_TRANSIT if k % 3 else OrderStatus.DISPATCHED
            elif back <= 4 and k % 4 == 0:
                status = OrderStatus.IN_TRANSIT
            elif n % 9 == 0:
                status = OrderStatus.RETURNED
            elif n % 13 == 0:
                status = OrderStatus.CANCELLED
            else:
                status = OrderStatus.DELIVERED
            dept, city = HISTORY_PLACES[(n * 5) % len(HISTORY_PLACES)]
            rows.append({
                "number": HISTORY_NUMBER + n, "status": status, "product": product,
                "title": title, "price": price, "units": units,
                "name": HISTORY_NAMES[n % len(HISTORY_NAMES)], "phone": f"+5730000004{n % 100:02d}",
                "department": dept, "city": city,
                "carrier": HISTORY_CARRIERS[n % len(HISTORY_CARRIERS)],
                "freight": 13900 + (n * 700) % 4200,
                "created_at": now - timedelta(days=back, hours=(k * 3 + n) % 11),
            })
    return rows


async def seed_sales_history(now: datetime | None = None) -> int:
    """Create the past orders once (idempotent). Each carries a risk assessment with its freight,
    as the real flow leaves it, so the money figures use a known freight."""
    from app.services.demo import DEMO_SHOPIFY_BASE, DEMO_TAG

    now = now or datetime.now(UTC)
    async with _factory()() as session:
        first = HISTORY_FIRST
        if (await session.execute(select(Order.id).where(Order.shopify_id == first))).first():
            return 0
        rows = history_orders(now)
        for r in rows:
            total = r["price"] * r["units"]
            order = Order(
                shopify_id=DEMO_SHOPIFY_BASE + r["number"], shopify_name=f"#{r['number']}",
                status=r["status"], customer_name=r["name"], phone=r["phone"],
                department=r["department"], city=r["city"], address1="Calle 10 # 20-30",
                address2="Centro", quantity=r["units"], total=total,
                carrier=None if r["status"] == OrderStatus.CANCELLED else r["carrier"],
                raw={"tags": DEMO_TAG, "tuyos_demo": True, "line_items": [{
                    "title": r["title"], "quantity": r["units"],
                    "price": f"{r['price']}.00", "sku": "",
                }]},
                created_at=r["created_at"], updated_at=r["created_at"],
            )
            order.events.append(OrderEvent(
                type="risk_assessed", source="system", created_at=r["created_at"],
                data={"freight": r["freight"], "profit": {"freight": r["freight"]}},
            ))
            session.add(order)
        await session.commit()
        return len(rows)


# Carrier history of the simulated Dropi account: per carrier, the delivery rate of its closed
# orders in each city (the rest of the carrier's cities use `base`) and the two statuses its open
# orders show. The differences are on purpose: Envía is best in the big cities but weak in
# Villavicencio, Inter wins there and in Santander, Coordinadora is the Atlántico carrier, TCC is
# average and has the most novelties; Veloces has three perfect orders (too few to trust).
HISTORY_CITIES = ["Bogotá", "Medellín", "Cali", "Barranquilla", "Bucaramanga", "Villavicencio"]
HISTORY_PER_CITY = 12  # orders per carrier and city; the last two are still open
HISTORY_RATES: dict[str, tuple[float, dict[str, float], tuple[str, str]]] = {
    "ENVIA": (0.86, {"Bogotá": 0.92, "Medellín": 0.90, "Villavicencio": 0.50,
                     "Barranquilla": 0.80}, ("EN TRANSITO", "EN REPARTO")),
    "INTERRAPIDISIMO": (0.78, {"Villavicencio": 0.90, "Bucaramanga": 0.90, "Bogotá": 0.70,
                               "Medellín": 0.70}, ("EN TRANSITO", "NOVEDAD")),
    "TCC": (0.70, {"Cali": 0.90, "Barranquilla": 0.60}, ("NOVEDAD", "INTENTO DE ENTREGA")),
    "COORDINADORA": (0.80, {"Barranquilla": 0.95, "Bucaramanga": 0.60},
                     ("EN TRANSITO", "PARA RECLAMAR EN OFICINA")),
}


def history_records(now: datetime) -> list[dict]:
    """Simulated Dropi orders of the last ~5 months (deterministic, no randomness)."""
    stamp = now.astimezone(timezone(timedelta(hours=-5))).replace(microsecond=0, tzinfo=None)
    records: list[dict] = []

    def add(carrier: str, city: str, status: str, back: int) -> None:
        n = len(records) + 1
        created = (stamp - timedelta(days=back)).isoformat()
        records.append({
            "order_id": str(HISTORY_BASE_ID + n), "status": status, "name": "Historial",
            "surname": f"Demo {n}", "phone": f"399{n:07d}", "dir": "", "city": city.upper(),
            "state": "", "products": [], "total": 79900, "shop_order_number": "",
            "tracking_code": f"9{n:011d}", "carrier": carrier, "novelty": "",
            "created_at": created, "updated_at": created, "history": [],
        })

    for c, (carrier, (base, rates, open_statuses)) in enumerate(HISTORY_RATES.items()):
        for k, city in enumerate(HISTORY_CITIES):
            closed = HISTORY_PER_CITY - 2
            delivered = round(rates.get(city, base) * closed)
            for i in range(HISTORY_PER_CITY):
                back = 6 + (i * 13 + k * 17 + c * 5) % 150
                if i < delivered:
                    status = "ENTREGADO"
                elif i < closed:
                    status = "DEVOLUCION"
                else:
                    status = open_statuses[i - closed]
                add(carrier, city, status, back)
    for i in range(3):
        add("VELOCES", "Bogotá", "ENTREGADO", 20 + i * 9)
    return records


async def seed_carrier_history(now: datetime | None = None) -> int:
    """Put a Dropi order history in the simulated account and read it with the REAL sync
    (idempotent), so the Transportadoras page and the carrier choice have data offline."""
    from app.models import CarrierOutcome
    from app.services import carriers
    from app.services.demo_dropi import DemoMcpSession, DemoStore
    from app.services.dropi_mcp import McpDropi

    now = now or datetime.now(UTC)
    async with _factory()() as session:
        if (await session.execute(select(CarrierOutcome.dropi_order_id).limit(1))).first():
            return 0
    store = DemoStore()
    records = history_records(now)

    def fn(state: dict) -> None:
        for rec in records:
            state["orders"].setdefault(rec["order_id"], rec)

    await store.mutate(fn)
    settings = get_settings()
    dropi = McpDropi(DemoMcpSession(store=store, real=None), settings)  # type: ignore[arg-type]
    async with _factory()() as session:
        return await carriers.sync_history(session, dropi, settings, now)


def _factory():
    import app.db as db

    return db.SessionLocal


async def _statuses() -> dict[str, str]:
    async with _factory()() as session:
        rows = await session.execute(
            select(Order.shopify_name, Order.status)
            .where(Order.shopify_id >= DEMO_SHOPIFY_BASE)
            .where(~Order.shopify_id.between(HISTORY_FIRST, HISTORY_LAST))
            .order_by(Order.shopify_id)
        )
        return {name: status.value for name, status in rows}


async def seed(queue: JobQueue | None = None) -> dict:
    """Create the demo orders by running the real flow. Does nothing if demo orders exist."""
    await seed_board()
    await seed_stock()
    await seed_ad_spend()
    existing = await _statuses()
    if existing:
        await seed_carrier_history()
        await seed_sales_history()
        return {"created": 0, "orders": existing}
    settings = get_settings()
    safe = _SafeQueue(queue)
    jobs = InlineJobs(safe)  # type: ignore[arg-type]
    by_number: dict[int, int] = {}

    async def create(spec: SeedOrder) -> None:
        async with _factory()() as session:
            order = await create_store_order(
                session, settings, jobs, scenario=spec.scenario, product=spec.product,
                number=spec.number, customer=spec.customer,
            )
            by_number[spec.number] = order.id

    async def confirm(spec: SeedOrder) -> None:
        async with _factory()() as session:
            await customer_says(session, settings, jobs, safe, spec.customer.phone, CONFIRM)

    first = [s for s in SEED if not s.late]
    for spec in first:  # S1: the orders arrive
        await create(spec)
    for spec in first:  # S2: customers confirm
        if spec.confirms:
            await confirm(spec)
    await run_job(jobs, "dispatch")  # S3: TuyOS looks in Dropi, then creates or links
    for spec in first:  # S4: Dropi moves the shipments, TuyOS syncs after each step
        for status in spec.path:
            async with _factory()() as session:
                novelty = spec.novelty if status == "NOVEDAD" else ""
                await advance_dropi(session, jobs, by_number[spec.number], status, novelty)
    async with _factory()() as session:  # S5: the customer with the novelty answers
        await customer_says(session, settings, jobs, safe, "3000000106", NOVELTY_REPLY)
    for spec in (s for s in SEED if s.late):  # S6: the duplicate
        await create(spec)
        await confirm(spec)
        await run_job(jobs, "dispatch")
    async with _factory()() as session:  # S7: messages show as delivered
        await settle_messages(session)
        await session.commit()
    await seed_carrier_history()  # after the orders: their cities teach the departments
    result = await _statuses()
    await seed_sales_history()  # after the count: the past orders are not part of the guion
    log.info("demo seed: %d orders", len(result))
    return {"created": len(result), "orders": result}


async def ensure_seeded(queue: JobQueue | None = None) -> bool:
    """Seed on start when the database has no orders at all. Returns True if it seeded."""
    settings = get_settings()
    if not (settings.demo_mode and settings.demo_seed_on_start):
        return False
    async with _factory()() as session:
        total = (await session.execute(select(func.count()).select_from(Order))).scalar() or 0
        if total:
            return False
        session.add(Setting(key=SEED_KEY, value={"at": datetime.now(UTC).isoformat()}))
        try:
            await session.commit()
        except IntegrityError:  # another process is seeding
            await session.rollback()
            return False
    await seed(queue if queue is not None else get_queue())
    return True
