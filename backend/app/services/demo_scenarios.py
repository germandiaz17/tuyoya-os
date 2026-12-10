"""Demo mode: scenarios for the newer features. Each one sets up the OUTSIDE world (a store order,
a customer who writes, a Dropi that refuses, an old notice, an Anthropic without credit) and then
runs the REAL production code: worker.dispatch_confirmed with its retries, risk.assess and the
city lookup, handle_inbound, sweep.run_followups, health.check_health, the board service...

Same philosophy as app/services/demo.py: nothing here writes `order.status`. The only liberties
are time ones, and they are stated in each scenario's message: the 2 and 10 minute waits of the
Dropi retry are skipped, and the notices of the follow-up scenario are made 25 h and 49 h old.
Used by POST /api/demo/scenarios (app/api/demo.py). Tests: tests/test_demo_scenarios_new.py.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Message, Order, OrderEvent, OrderStatus
from app.queue import JobQueue
from app.services.demo import (
    POLO_VARIANT,
    DemoCustomer,
    DemoError,
    InlineJobs,
    _load,
    advance_dropi,
    create_store_order,
    customer_says,
    run_job,
)
from app.services.demo_dropi import DemoStore
from app.services.demo_whatsapp import settle_messages
from app.services.orders import add_event
from app.services.sweep import run_followups

SCENARIO_KEYS = (
    "dropi_rechaza",
    "ciudad",
    "talla_color",
    "palabras_naturales",
    "novedad_sin_respuesta",
    "mensaje_sin_respuesta",
    "integracion_caida",
    "integracion_restablecida",
)

CONFIRM = "Sí, confirmo"
NATURAL_YES = "Así es mi pedido tal cual"
QUESTION = "Una pregunta: ¿le puedo pagar al mensajero por transferencia?"
NOVELTY_TEXT = "Dirección no encontrada"
CREDIT_ERROR = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)
# Rejections the simulator holds for a buyer: 3 dispatch tries x 2 payloads each (see
# McpDropi.create_order). The scenario clears what is left when it ends, so a retry is accepted.
REJECTIONS = 6

NAMES = [
    "Alejandra Rincón Vega", "Camilo Bernal Soto", "Natalia Quiroga Lema",
    "Esteban Londoño Ruiz", "Mariana Escobar Pardo", "Felipe Arévalo Cruz",
    "Juliana Salazar Nieto", "Daniel Vélez Parra",
]
# Phone ranges (3000000 + 3 digits) per scenario; 30000008xx are the buyers Dropi's core refuses.
RANGES = {
    "dropi_rechaza": (801, 899),
    "ciudad": (311, 340),
    "talla_color": (341, 360),
    "palabras_naturales": (361, 380),
    "novedad_sin_respuesta": (381, 420),
    "mensaje_sin_respuesta": (421, 440),
}


@dataclass(slots=True)
class ScenarioResult:
    message: str
    order_id: int | None = None
    ok: bool = True


async def _customer(
    session: AsyncSession, key: str, city: str, department: str,
    address1: str = "Carrera 15 # 85-20", address2: str = "Barrio Chicó",
) -> DemoCustomer:
    """A customer with a phone of the scenario's range that has no order yet."""
    low, high = RANGES[key]
    used = set((await session.execute(select(Order.phone))).scalars())
    phones = [f"3000000{n}" for n in range(low, high + 1)]
    free = [p for p in phones if f"+57{p}" not in used]
    phone = free[0] if free else phones[len(used) % len(phones)]
    name = NAMES[int(phone[-3:]) % len(NAMES)]
    return DemoCustomer(name, phone, department, city, address1, address2)


async def _confirm(session, settings, jobs, queue, phone: str) -> None:
    await customer_says(session, settings, jobs, queue, phone, CONFIRM)


async def _reload(session: AsyncSession, order_id: int) -> Order:
    session.expire_all()
    return await _load(session, order_id)


# --- 1. Dropi refuses the order -----------------------------------------------------------


async def _skip_wait(session: AsyncSession, order: Order) -> bool:
    """Make the last Dropi retry due now (the real wait is 2 min, then 10 min)."""
    last = next((e for e in reversed(order.events) if e.type == "dropi_create_retry"), None)
    if last is None:
        return False
    stamp = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    last.data = {**last.data, "retry_after": stamp, "adelantado": True}
    await session.commit()
    return True


async def dropi_rechaza(session, settings, jobs, queue) -> ScenarioResult:
    customer = await _customer(session, "dropi_rechaza", "Bogotá", "Bogotá D.C.")
    order_id = (await create_store_order(session, settings, jobs, customer=customer)).id
    store = DemoStore()
    await store.set_reject(customer.phone, REJECTIONS)
    try:
        await _confirm(session, settings, jobs, queue, customer.phone)
        for _ in range(4):  # first try, retry at 2 min, retry at 10 min, then the exception
            await run_job(jobs, "dispatch")
            order = await _reload(session, order_id)
            if order.status != OrderStatus.CONFIRMED or not await _skip_wait(session, order):
                break
    finally:
        await store.set_reject(customer.phone, 0)  # Dropi "recovers": the retry will go through
    order = await _reload(session, order_id)
    tries = sum(1 for e in order.events if e.type == "dropi_create_retry") + 1
    if order.status != OrderStatus.EXCEPTION:
        return ScenarioResult(
            f"{order.shopify_name}: Dropi rechazó {tries - 1} vez/veces y TuyOS sigue reintentando",
            order_id, ok=False,
        )
    return ScenarioResult(
        f"{order.shopify_name}: Dropi respondió «core rejected the request» {tries} veces "
        "(la demo adelantó las esperas de 2 y 10 min). Quedó en excepción: abre el pedido y "
        "pulsa «Reintentar en Dropi».",
        order_id,
    )


# --- 2. A city Dropi does not know ---------------------------------------------------------


async def ciudad(session, settings, jobs, queue) -> ScenarioResult:
    found = await _customer(
        session, "ciudad", "Cali Valle", "Valle del Cauca", "Avenida 6N # 23-45", "Barrio Granada"
    )
    ok_id = (await create_store_order(session, settings, jobs, customer=found)).id
    await _confirm(session, settings, jobs, queue, found.phone)
    await run_job(jobs, "dispatch")
    ok_order = await _reload(session, ok_id)
    ok_name, ok_status = ok_order.shopify_name, ok_order.status.value
    lost = await _customer(
        session, "ciudad", "Valle del Sol", "Cundinamarca", "Calle 13 # 7-22", "Barrio Centro"
    )
    bad_id = (await create_store_order(session, settings, jobs, customer=lost)).id
    bad = await _reload(session, bad_id)
    asked = any(e.type == "city_unrecognized" for e in bad.events)
    return ScenarioResult(
        f"{ok_name} dice «Cali Valle»: TuyOS lo limpió y Dropi lo reconoce como CALI "
        f"({ok_status}). {bad.shopify_name} dice «Valle del Sol»: Dropi no la conoce"
        + (", así que TuyOS le pidió la ciudad (el municipio) al cliente en vez de confirmar."
           if asked else "."),
        bad_id, ok=asked,
    )


# --- 3. Size and color ---------------------------------------------------------------------


async def talla_color(session, settings, jobs, queue) -> ScenarioResult:
    customer = await _customer(session, "talla_color", "Medellín", "Antioquia",
                               "Carrera 43A # 14-50", "Barrio El Poblado")
    order_id = (await create_store_order(
        session, settings, jobs, product="polo", customer=customer, variant=POLO_VARIANT
    )).id
    await _confirm(session, settings, jobs, queue, customer.phone)
    await run_job(jobs, "dispatch")
    order = await _reload(session, order_id)
    return ScenarioResult(
        f"{order.shopify_name}: el cliente confirmó «Polo Piqué Premium ({POLO_VARIANT[0]})» y "
        f"TuyOS creó el pedido en Dropi con variation_id {POLO_VARIANT[1]}.",
        order_id,
    )


# --- 4. A natural yes ----------------------------------------------------------------------


async def palabras_naturales(session, settings, jobs, queue) -> ScenarioResult:
    customer = await _customer(session, "palabras_naturales", "Barranquilla", "Atlántico",
                               "Calle 84 # 51B-20", "Barrio El Prado")
    order_id = (await create_store_order(session, settings, jobs, customer=customer)).id
    # queue=None: nothing is handed to the assistant; the confirmation is the rule's alone.
    await customer_says(session, settings, jobs, None, customer.phone, NATURAL_YES)
    order = await _reload(session, order_id)
    done = order.status == OrderStatus.CONFIRMED
    return ScenarioResult(
        f"El cliente de {order.shopify_name} escribió «{NATURAL_YES}» y TuyOS "
        + ("lo confirmó sin asistente de IA." if done else "no lo entendió como un sí."),
        order_id, ok=done,
    )


# --- 5. A novelty nobody answers -----------------------------------------------------------


async def _age(session: AsyncSession, order: Order, hours: int) -> None:
    """Make the order's whole story `hours` older (events and messages), so the notice looks
    like it went out that long ago."""
    delta = timedelta(hours=hours)
    for event in (await session.execute(
        select(OrderEvent).where(OrderEvent.order_id == order.id)
    )).scalars():
        if event.created_at:
            event.created_at = event.created_at - delta
    for message in (await session.execute(
        select(Message).where(Message.order_id == order.id)
    )).scalars():
        if message.created_at:
            message.created_at = message.created_at - delta
    await session.commit()


async def novedad_sin_respuesta(session, settings, jobs, queue) -> ScenarioResult:
    ids, phones = [], []
    for _ in range(2):
        customer = await _customer(session, "novedad_sin_respuesta", "Cali", "Valle del Cauca",
                                   "Avenida 6N # 23-45", "Barrio Granada")
        ids.append((await create_store_order(session, settings, jobs, customer=customer)).id)
        phones.append(customer.phone)
    for phone in phones:
        await _confirm(session, settings, jobs, queue, phone)
    await run_job(jobs, "dispatch")
    for order_id in ids:
        for status in ("GUIA GENERADA", "EN TRANSITO", "NOVEDAD"):
            note = NOVELTY_TEXT if status == "NOVEDAD" else ""
            session.expire_all()  # dispatch and the sync ran in their own sessions
            await advance_dropi(session, jobs, order_id, status, note)
    day_id, two_days_id = ids
    await _age(session, await _reload(session, day_id), 25)
    await _age(session, await _reload(session, two_days_id), 49)
    done = await run_followups(session, settings)
    await settle_messages(session)
    await session.commit()
    seen = []
    for order_id in (day_id, two_days_id):
        order = await _reload(session, order_id)
        seen.append((order.shopify_name, {e.type for e in order.events}))
    (day_name, day_types), (two_name, two_types) = seen
    resent = sum("followup_resent" in t for t in (day_types, two_types))
    alerts = sum("followup_alert" in t for t in (day_types, two_types))
    return ScenarioResult(
        f"{day_name} lleva 25 h con la novedad sin respuesta: TuyOS reenvió la plantilla. "
        f"{two_name} lleva 49 h: además dejó la alerta al dueño (en el celular "
        f"llegaría como notificación; aquí queda en su historial). Reenvíos: {resent}, "
        f"alertas: {alerts}.",
        two_days_id, ok=bool(done["resent"]) and bool(done["alerts"]),
    )


# --- 6. A message nobody answered ----------------------------------------------------------


async def mensaje_sin_respuesta(session, settings, jobs, queue) -> ScenarioResult:
    customer = await _customer(session, "mensaje_sin_respuesta", "Bucaramanga", "Santander",
                               "Carrera 27 # 45-18", "Barrio Cabecera")
    order_id = (await create_store_order(session, settings, jobs, customer=customer)).id
    # queue=None: the answer job is never queued, as when the assistant is down.
    await customer_says(session, settings, jobs, None, customer.phone, QUESTION)
    order = await _reload(session, order_id)
    return ScenarioResult(
        f"El cliente de {order.shopify_name} escribió «{QUESTION[:40]}…» y nadie respondió. "
        f"Abre Chats, entra a la conversación de {customer.name.split()[0]} y pulsa "
        "«Volver a responder».",
        order_id,
    )


# --- 7. A broken integration ---------------------------------------------------------------


async def _any_order(session, settings, jobs) -> Order:
    row = (await session.execute(
        select(Order).where(Order.shopify_id >= 990_000_000_000_000).order_by(Order.id.desc())
    )).scalars().first()
    if row is not None:
        return await _load(session, row.id)
    return await create_store_order(session, settings, jobs)


async def integracion_caida(session, settings, jobs, queue) -> ScenarioResult:
    from app import worker

    order = await _any_order(session, settings, jobs)
    order_id = order.id
    add_event(order, "assistant_failed", "system", {"error": CREDIT_ERROR[:300]})
    await session.commit()
    summary = await worker.check_health(jobs.ctx())
    return ScenarioResult(
        "El asistente falló por falta de crédito en Anthropic: salió el aviso rojo arriba y "
        "Integraciones muestra «Sin crédito en la API de Anthropic». "
        f"Chequeo de salud: {summary}.",
        order_id, ok="anthropic" in summary,
    )


async def integracion_restablecida(session, settings, jobs, queue) -> ScenarioResult:
    from app import worker

    order = await _any_order(session, settings, jobs)
    order_id = order.id
    add_event(order, "chat_answered", "assistant", {"message_id": 0, "demo": True})
    await session.commit()
    summary = await worker.check_health(jobs.ctx())
    return ScenarioResult(
        f"El asistente volvió a responder: el aviso rojo se quitó. Chequeo de salud: {summary}.",
        order_id, ok="anthropic" not in summary,
    )


RUNNERS = {
    "dropi_rechaza": dropi_rechaza,
    "ciudad": ciudad,
    "talla_color": talla_color,
    "palabras_naturales": palabras_naturales,
    "novedad_sin_respuesta": novedad_sin_respuesta,
    "mensaje_sin_respuesta": mensaje_sin_respuesta,
    "integracion_caida": integracion_caida,
    "integracion_restablecida": integracion_restablecida,
}


async def run_scenario(
    session: AsyncSession, settings: Settings, queue: JobQueue | None, key: str
) -> tuple[ScenarioResult, InlineJobs]:
    """Run one scenario. Returns its result and the inline jobs it ran (for the step report)."""
    runner = RUNNERS.get(key)
    if runner is None:
        raise DemoError(422, f"Escenario desconocido: {key}")
    jobs = InlineJobs(queue)
    return await runner(session, settings, jobs, queue), jobs
