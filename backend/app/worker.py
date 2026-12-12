"""Background worker (arq). Run with: arq app.worker.WorkerSettings

Pipeline: a new order is validated (R1, R2, R5) and ends as validated / needs_info / exception.
Validated orders get the risk rules (R4, R3) and the WhatsApp confirmation template (respecting
quiet hours); orders missing data get a request for it; customer replies are read by the chat
assistant. Confirmed orders are linked or created in Dropi by `dispatch_confirmed`.
Jobs (WorkerSettings.functions, 19): process_new_order, revalidate_order, revalidate_waiting,
send_confirmation, send_missing_info, remind_confirmation, answer_customer, send_ack,
sweep_shipments, push_attention, dispatch_confirmed, send_auto_notice, sync_statuses,
dropi_keepalive, follow_up_notices, check_health, stock_snapshot, sync_meta_insights,
sync_carrier_history.
Crons (13 entries): sweep_shipments at 08:00 and 19:30 Bogotá, push_attention and
dispatch_confirmed every minute, sync_statuses every 15 minutes, dropi_keepalive every 5
minutes, revalidate_waiting hourly at minute 5, follow_up_notices hourly at minute 20, check_health
every 10 minutes, stock_snapshot every 3 hours at minute 45, sync_meta_insights hourly at minute 25,
requeue_received every 5 minutes (orders stuck in RECEIVED), sync_carrier_history daily at 04:10
Bogotá (09:10 UTC).
Invariants:
- `list_orders` runs before every `create_order`: an existing Dropi order is linked, not created.
- If Dropi cannot be asked (or errors), nothing is created and the next minute tries again.
- Jobs are idempotent: queued with a `job_id`, and each one re-checks the order's status.
- Every Dropi call leaves a `tool_call` event on the order.
- The carrier always comes from our own choice (risk assessment or `carrier_selected`), never
  from Dropi's default; no carrier means exception, not a create.
- Without the assistant (not configured or failing), `answer_customer` reads address/surname
  replies by rule (services/reply_fallback.py) so a needs_info order does not stay stuck.
On failure: transient create errors retry (2 min, then 10 min, 3 attempts) and then go to
exception; a rejection or an unknown error goes to exception at once.
Tests: tests/test_risk_dispatch.py, tests/test_dispatch_mcp.py, tests/test_whatsapp.py,
tests/test_assistant.py, tests/test_worker_fallback.py
"""

import logging
import re
import time
from datetime import UTC, datetime, timedelta

from arq import Retry, cron
from arq.connections import RedisSettings
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db import SessionLocal
from app.models import Message, MessageDirection, Order, OrderStatus, Setting
from app.services.alerts import clear_alert, raise_alert
from app.services.assistant import STATUS_LABELS, ToolsCtx, get_assistant, history
from app.services.conversations import ASSISTED, ack_text, missing_info_text
from app.services.dispatch import build_request
from app.services.dropi import DropiOrder, active_dropi_mcp, get_dropi
from app.services.dropi_errors import (
    DropiAuthError,
    DropiNoFunds,
    DropiRejected,
    DropiUnavailable,
    safe_error,
)
from app.services.dropi_mcp import get_dropi_mcp
from app.services.dropi_status import (
    CONFIRM_IN_DROPI,
    PENDING_CONFIRMATION,
    classify,
    normalize,
)
from app.services.health import check_health
from app.services.orders import add_event, edit_order, set_status
from app.services.push import notify_attention
from app.services.reply_fallback import apply_reply
from app.services.requeue import requeue_received
from app.services.review import missing_for, review
from app.services.risk import _national, assess, choose_carrier
from app.services.schedule import next_send_time
from app.services.shipments import apply_shipment
from app.services.sweep import run_followups, run_sweep, sync_shipments
from app.services.templates import CONFIRMATION, MISSING_INFO, REMINDER, get_template
from app.services.whatsapp import WhatsAppError, get_whatsapp

log = logging.getLogger(__name__)


WA_MAX_TRIES = 4
WA_BACKOFF = (60, 300, 900)  # seconds before attempt 2, 3, 4
_WA_HTTP = re.compile(r"HTTP (\d{3})")


def _wa_auth_error(message: str) -> bool:
    """401 or Meta error code 190 (expired / invalid access token)."""
    return "HTTP 401" in message or bool(re.search(r"\b190\b", message))


def _wa_transient(message: str) -> bool:
    """5xx and 429 (and errors without a status) are worth retrying; other 4xx are not."""
    found = _WA_HTTP.search(message)
    if found is None:
        return True
    code = int(found.group(1))
    return code >= 500 or code in (408, 429)


async def _send_failed(ctx: dict, exc: WhatsAppError) -> None:
    """A WhatsApp send failed: alert on auth errors, retry transient ones (bounded), else raise."""
    message = str(exc)
    if _wa_auth_error(message):
        await raise_alert(
            "whatsapp",
            "WhatsApp rechazó el token (401/190): renuévalo para que salgan los mensajes",
        )
        raise exc
    tries = int(ctx.get("job_try", 1) or 1)
    if _wa_transient(message) and tries < WA_MAX_TRIES:
        raise Retry(defer=WA_BACKOFF[min(tries, len(WA_BACKOFF)) - 1]) from exc
    raise exc


async def _follow_up(ctx: dict, order_id: int, status: OrderStatus, tag: str = "") -> None:
    """Queue the next step for an order that has just been (re)validated."""
    redis = ctx.get("redis")
    if redis is None:
        return
    job = {OrderStatus.VALIDATED: "send_confirmation", OrderStatus.NEEDS_INFO: "send_missing_info"}
    name = job.get(status)
    if name:
        await redis.enqueue_job(name, order_id, _job_id=f"{name}:{order_id}{tag}")


async def process_new_order(ctx: dict, order_id: int) -> str:
    """Validate a freshly ingested order and queue its next step.

    Returns: "skipped" if the order is no longer RECEIVED (a retried job is harmless).
    """
    async with SessionLocal() as session:
        query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None:
            log.warning("order %s not found", order_id)
            return "missing"
        if order.status != OrderStatus.RECEIVED:
            return "skipped"  # already handled (e.g. job retried)
        status = review(order, get_settings())
        await session.commit()
        log.info("order %s (%s) -> %s", order.id, order.shopify_name, status)

    await _follow_up(ctx, order_id, status)
    return str(status)


async def revalidate_order(ctx: dict, order_id: int, token: str = "") -> str:
    """Re-run the rules after the data changed (panel edit or Shopify update)."""
    async with SessionLocal() as session:
        query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status not in (OrderStatus.NEEDS_INFO, OrderStatus.EXCEPTION):
            return "skipped"
        status = review(order, get_settings())
        await session.commit()

    await _follow_up(ctx, order_id, status, tag=f":r{token}")
    return str(status)


def _last_missing(order: Order) -> list | None:
    return next(
        (e.data.get("fields") for e in reversed(order.events) if e.type == "missing_data"), None
    )


async def revalidate_waiting(ctx: dict) -> int:
    """Hourly: re-run the rules on every order waiting for data (needs_info).

    Catches orders that became valid without a trigger (a rule or setting changed, a data fix
    that skipped `revalidate_order`). An order that validates gets its confirmation through
    `_follow_up`. One still waiting is left alone: `review` records `missing_data` only when
    the missing fields change, and `send_missing_info` never asks twice for the same fields.
    Returns how many orders became validated.
    """
    settings = get_settings()
    tag = f":w{datetime.now(UTC):%Y%m%d%H}"
    follow: list[tuple[int, OrderStatus]] = []
    async with SessionLocal() as session:
        query = (
            select(Order)
            .where(Order.status == OrderStatus.NEEDS_INFO)
            .options(selectinload(Order.events))
        )
        for order in (await session.execute(query)).scalars():
            before = _last_missing(order)
            status = review(order, settings)
            if status == OrderStatus.VALIDATED or (
                status == OrderStatus.NEEDS_INFO and _last_missing(order) != before
            ):
                follow.append((order.id, status))
        await session.commit()
    for order_id, status in follow:
        await _follow_up(ctx, order_id, status, tag=tag)
    return sum(1 for _, status in follow if status == OrderStatus.VALIDATED)


async def send_missing_info(ctx: dict, order_id: int) -> str:
    """Ask the customer, by WhatsApp, for the data the order lacks (R2/R5)."""
    settings = get_settings()
    now = datetime.now(UTC)
    send_at = next_send_time(
        now, settings.timezone, settings.quiet_before_hour, settings.quiet_after_hour
    )
    if send_at > now and ctx.get("redis") is not None:
        await ctx["redis"].enqueue_job(
            "send_missing_info",
            order_id,
            _job_id=f"send_missing_info:{order_id}:{send_at:%Y%m%d%H}",
            _defer_until=send_at,
        )
        return "deferred"

    async with SessionLocal() as session:
        # Row lock: a Shopify update can queue a second job for the same order at the same
        # moment; the lock makes the second one see the first one's event and skip.
        query = (
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.events))
            .with_for_update(of=Order)
        )
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status != OrderStatus.NEEDS_INFO:
            return "skipped"
        fields = next(
            (e.data.get("fields") for e in reversed(order.events) if e.type == "missing_data"), []
        )
        if not order.phone:
            set_status(order, OrderStatus.EXCEPTION, "R5: sin teléfono, no se puede escribir")
            await session.commit()
            return "no_phone"
        asked = [e.data.get("fields") for e in order.events if e.type == "missing_data_requested"]
        if fields in asked:
            return "skipped"  # already asked for exactly this
        whatsapp = get_whatsapp()
        if not whatsapp.configured:
            add_event(order, "whatsapp_not_configured", "system", {})
            await session.commit()
            return "not_configured"

        template = get_template(settings.whatsapp_template_missing_data, MISSING_INFO)
        params = template.params(order, fields)
        try:
            wamid = await whatsapp.send_template(
                order.phone,
                template.name,
                settings.whatsapp_template_language,
                params,
            )
        except WhatsAppError as exc:
            add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
            await session.commit()
            await _send_failed(ctx, exc)
        session.add(
            Message(
                order_id=order.id,
                phone=order.phone,
                direction=MessageDirection.OUTBOUND,
                template=template.name,
                body=template.render(params),
                external_id=wamid,
                status="sent",
            )
        )
        add_event(order, "missing_data_requested", "system", {"fields": fields})
        await session.commit()
        log.info("order %s: missing-data request sent (%s)", order.id, wamid)
        return "sent"


async def send_confirmation(ctx: dict, order_id: int, immediate: bool = False) -> str:
    """Send the WhatsApp confirmation template, respecting quiet hours.

    `immediate` skips quiet hours: used when answering a customer who is writing right now.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    send_at = next_send_time(
        now, settings.timezone, settings.quiet_before_hour, settings.quiet_after_hour
    )
    if not immediate and send_at > now and ctx.get("redis") is not None:
        await ctx["redis"].enqueue_job(
            "send_confirmation",
            order_id,
            _job_id=f"send_confirmation:{order_id}:{send_at:%Y%m%d%H}",
            _defer_until=send_at,
        )
        return "deferred"

    async with SessionLocal() as session:
        # Row lock: a Shopify update can queue a second job for the same order at the same
        # moment; the lock makes the second one see the first one's event and skip.
        query = (
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.events))
            .with_for_update(of=Order)
        )
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status != OrderStatus.VALIDATED or not order.phone:
            return "skipped"
        verdict = await assess(order, get_dropi(), settings)
        if verdict.data.get("city_unrecognized"):
            # Dropi has no such city: ask the customer for the municipality (missing-data flow)
            # instead of sending a confirmation for an order that cannot ship.
            add_event(order, "city_unrecognized", "system", {
                "city": order.city, "department": order.department,
                "message": verdict.reason})
            status = review(order, settings)
            await session.commit()
            await _follow_up(ctx, order_id, status, tag=":city")
            return "needs_city" if status == OrderStatus.NEEDS_INFO else str(status)
        if verdict.warning:
            add_event(order, "risk_warning", "system",
                      {"rule": "R3" if "fingerprint_error" in verdict.data else "R4",
                       "message": verdict.warning, **verdict.data})
        # The risk rules decide whether the order ships, never whether the customer is written to:
        # a blocked order still gets its confirmation and `dispatch_confirmed` holds it afterwards.
        if not verdict.ok or "carrier" in verdict.data or verdict.level != "green":
            add_event(order, "risk_assessed", "system", verdict.record())
        whatsapp = get_whatsapp()
        if not whatsapp.configured:
            add_event(order, "whatsapp_not_configured", "system", {})
            await session.commit()
            return "not_configured"

        template = get_template(settings.whatsapp_template_confirmation, CONFIRMATION)
        params = template.params(order)
        try:
            wamid = await whatsapp.send_template(
                order.phone,
                template.name,
                settings.whatsapp_template_language,
                params,
            )
        except WhatsAppError as exc:
            add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
            await session.commit()
            await _send_failed(ctx, exc)
        session.add(
            Message(
                order_id=order.id,
                phone=order.phone,
                direction=MessageDirection.OUTBOUND,
                template=template.name,
                body=template.render(params),
                external_id=wamid,
                status="sent",
            )
        )
        held = f" · despacho en espera: {verdict.reason}" if not verdict.ok else ""
        set_status(order, OrderStatus.AWAITING_CONFIRMATION,
                   f"confirmación enviada por WhatsApp{held}"[:255])
        await session.commit()
        log.info("order %s: confirmation sent (%s)", order.id, wamid)

    await _schedule_reminders(ctx, order_id)
    return "sent"


async def _schedule_reminders(ctx: dict, order_id: int) -> None:
    """Queue the reminders and the final escalation, counted from now."""
    redis = ctx.get("redis")
    if redis is None:
        return
    settings = get_settings()
    steps = [
        (1, settings.reminder_first_hours),
        (2, settings.reminder_second_hours),
        (3, settings.reminder_expire_hours),
    ]
    for step, hours in steps:
        await redis.enqueue_job(
            "remind_confirmation",
            order_id,
            step,
            _job_id=f"remind_confirmation:{order_id}:{step}",
            _defer_by=timedelta(hours=hours),
        )


async def remind_confirmation(ctx: dict, order_id: int, step: int) -> str:
    """Steps 1 and 2: remind the customer. Step 3: no answer, hand the order to a human."""
    settings = get_settings()
    now = datetime.now(UTC)
    send_at = next_send_time(
        now, settings.timezone, settings.quiet_before_hour, settings.quiet_after_hour
    )
    if step < 3 and send_at > now and ctx.get("redis") is not None:
        await ctx["redis"].enqueue_job(
            "remind_confirmation",
            order_id,
            step,
            _job_id=f"remind_confirmation:{order_id}:{step}:{send_at:%Y%m%d%H}",
            _defer_until=send_at,
        )
        return "deferred"

    async with SessionLocal() as session:
        query = (
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.events), selectinload(Order.messages))
        )
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status != OrderStatus.AWAITING_CONFIRMATION:
            return "skipped"  # confirmed, cancelled, or otherwise handled meanwhile

        if step >= 3:
            set_status(
                order,
                OrderStatus.EXCEPTION,
                "sin respuesta del cliente tras 2 recordatorios",
            )
            await session.commit()
            return "escalated"

        last_template = max(
            (m.id for m in order.messages if m.template and m.direction == "outbound"),
            default=0,
        )
        if any(
            m.direction == MessageDirection.INBOUND and m.id > last_template
            for m in order.messages
        ):
            return "customer_active"  # the customer wrote back; the chat assistant handles it
        if not order.phone:
            return "no_phone"
        whatsapp = get_whatsapp()
        if not whatsapp.configured:
            add_event(order, "whatsapp_not_configured", "system", {})
            await session.commit()
            return "not_configured"

        template = get_template(settings.whatsapp_template_reminder, REMINDER)
        params = template.params(order)
        try:
            wamid = await whatsapp.send_template(
                order.phone,
                template.name,
                settings.whatsapp_template_language,
                params,
            )
        except WhatsAppError as exc:
            add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
            await session.commit()
            await _send_failed(ctx, exc)
        session.add(
            Message(
                order_id=order.id,
                phone=order.phone,
                direction=MessageDirection.OUTBOUND,
                template=template.name,
                body=template.render(params),
                external_id=wamid,
                status="sent",
            )
        )
        add_event(order, "reminder_sent", "system", {"step": step})
        await session.commit()
        log.info("order %s: reminder %s sent (%s)", order.id, step, wamid)
        return "sent"


# ---- chat assistant --------------------------------------------------------------------------

EXCEPTION_ACK = "Gracias por escribirnos. Un asesor revisará tu pedido y te escribirá por aquí."
CONFIRM_REMINDER = (
    "Tu pedido está listo para despacho. Para enviarlo, escríbeme *sí* o toca el botón "
    "*Sí, confirmo* del mensaje anterior. 🙌"
)
SITUATIONS = {
    OrderStatus.NEEDS_INFO: (
        "Aún faltan estos datos para despachar: {missing}. Pídelos (si el cliente acaba de darlos, "
        "guárdalos con la herramienta)."
    ),
    OrderStatus.AWAITING_CONFIRMATION: (
        "Los datos están completos y el pedido espera que el cliente confirme. Si dice claramente "
        "que sí, usa confirmar_pedido. Si pregunta algo, respóndelo y recuérdale que puede "
        "escribir 'sí' o tocar el botón 'Sí, confirmo' del mensaje anterior."
    ),
    OrderStatus.CONFIRMED: (
        "El cliente ya confirmó y el pedido está por despacharse. Responde su mensaje; si "
        "pregunta por su envío, consulta el estado."
    ),
}
SHIPPING_SITUATION = (
    "El pedido ya está en el proceso de envío (estado: {status}). Si pregunta dónde va, consulta "
    "el estado del envío. Si quiere cambiar la dirección, recoger o reclamar algo, pásalo a "
    "un asesor."
)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _reply_text(order: Order) -> str:
    """What the customer wrote since we last asked for data (the last message if never asked)."""
    inbound = [m for m in order.messages if m.direction == MessageDirection.INBOUND]
    asked = [e.created_at for e in order.events if e.type == "missing_data_requested"]
    if asked and inbound:
        since = _aware(max(asked))
        recent = [m for m in inbound if _aware(m.created_at) > since]
        inbound = recent or inbound[-1:]
    elif inbound:
        inbound = inbound[-1:]
    return " ".join(m.body.strip() for m in inbound if m.body and m.body.strip())


async def _fallback_reply(ctx: dict, session, order: Order, settings, message_id: int) -> bool:
    """Read the customer's reply without the assistant (see services/reply_fallback.py).

    Applies the address / surname through the same edit as the panel (kept across Shopify
    updates), records `reply_applied` and re-reviews. Returns True when the order became
    VALIDATED: the changes are committed and the confirmation is queued right away.
    """
    if order.status != OrderStatus.NEEDS_INFO:
        return False
    if any(e.type == "reply_applied" and e.data.get("message_id") == message_id
           for e in order.events):
        return False  # a retried job must not apply the same reply twice
    text = _reply_text(order)
    result = apply_reply(order, text, missing_for(order, settings), settings)
    if result is None:
        return False
    edit_order(order, result.changes, "system", "respuesta del cliente (sin asistente)",
               allow_empty=("address2",))
    add_event(order, "reply_applied", "system", {
        "fields": sorted(result.changes), "kind": result.kind, "text": text[:200],
        "message_id": message_id})
    status = review(order, settings)
    if status == OrderStatus.VALIDATED:
        add_event(order, "chat_answered", "system", {"message_id": message_id})
    await session.commit()
    if status != OrderStatus.VALIDATED:
        return False
    if ctx.get("redis") is not None:
        await ctx["redis"].enqueue_job(
            "send_confirmation", order.id, True, _job_id=f"send_confirmation:m{message_id}"
        )
    return True


async def answer_customer(ctx: dict, order_id: int, message_id: int) -> str:
    """Read the customer's latest messages and answer by WhatsApp with the tool-using agent."""
    settings = get_settings()
    assistant = get_assistant()
    whatsapp = get_whatsapp()
    async with SessionLocal() as session:
        query = (
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.events), selectinload(Order.messages))
        )
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status not in ASSISTED or not order.phone:
            return "skipped"
        inbound = [m for m in order.messages if m.direction == MessageDirection.INBOUND]
        if not inbound or inbound[-1].id != message_id:
            return "superseded"  # a newer message arrived; its job answers everything
        if any(
            e.type == "chat_answered" and e.data.get("message_id") == message_id
            for e in order.events
        ):
            return "skipped"
        if not assistant.configured and await _fallback_reply(
            ctx, session, order, settings, message_id
        ):
            return "fallback_validated"
        if not assistant.configured or not whatsapp.configured:
            add_event(order, "assistant_not_configured", "system", {})
            await session.commit()
            return "not_configured"

        turns = history(order.messages)
        missing = missing_for(order, settings)
        status_before = order.status
        situation = SITUATIONS.get(status_before) or SHIPPING_SITUATION.format(
            status=STATUS_LABELS.get(status_before, status_before.value)
        )
        situation = situation.format(missing=", ".join(missing) or "ninguno")
        mcp = active_dropi_mcp() if settings.demo_mode else get_dropi_mcp()
        tools_ctx = ToolsCtx(order=order, settings=settings, mcp=mcp)
        try:
            outcome = await assistant.run(order, turns, missing, situation, tools_ctx)
        except Exception as exc:  # noqa: BLE001
            # The model or the network failed: keep what the tools already did and hand over.
            log.exception("order %s: assistant failed", order.id)
            add_event(order, "assistant_failed", "system", {"error": safe_error(str(exc), 300)})
            await session.commit()
            await raise_alert("assistant", f"{type(exc).__name__}: {safe_error(str(exc), 300)}",
                              settings=settings)
            if await _fallback_reply(ctx, session, order, settings, message_id):
                return "fallback_validated"
            raise
        await clear_alert("assistant")

        text: str | None = outcome.text
        if order.status == OrderStatus.VALIDATED:
            # Data complete: the confirmation template (with buttons) recaps the order.
            add_event(order, "chat_answered", "assistant", {"message_id": message_id})
            await session.commit()
            if ctx.get("redis") is not None:
                await ctx["redis"].enqueue_job(
                    "send_confirmation", order_id, True, _job_id=f"send_confirmation:m{message_id}"
                )
            return "validated"
        if order.status == OrderStatus.EXCEPTION:
            text = EXCEPTION_ACK
        elif outcome.confirmed and order.status == OrderStatus.CONFIRMED:
            text = ack_text(order, "confirm")  # same thank-you as the button
            add_event(order, "ack_sent", "system", {"kind": "confirm"})
        elif order.status == OrderStatus.NEEDS_INFO:
            now_missing = missing_for(order, settings)
            text = text or missing_info_text(order, now_missing)
            add_event(order, "missing_data_requested", "assistant", {"fields": now_missing})
        elif order.status == OrderStatus.AWAITING_CONFIRMATION:
            text = text or CONFIRM_REMINDER

        if not text:  # shipping / confirmed orders: nothing worth saying
            add_event(order, "chat_answered", "assistant", {"message_id": message_id})
            await session.commit()
            return "no_reply"
        try:
            wamid = await whatsapp.send_text(order.phone, text)
        except WhatsAppError as exc:
            add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
            await session.commit()
            await _send_failed(ctx, exc)
        session.add(
            Message(
                order_id=order.id,
                phone=order.phone,
                direction=MessageDirection.OUTBOUND,
                body=text,
                external_id=wamid,
                status="sent",
            )
        )
        add_event(order, "chat_answered", "assistant", {"message_id": message_id})
        await session.commit()
        log.info("order %s: answered customer (%s)", order.id, order.status)
        return str(order.status)


async def send_ack(ctx: dict, order_id: int, kind: str) -> str:
    """Thank the customer right after they confirm or cancel (inside the 24h window)."""
    async with SessionLocal() as session:
        query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or not order.phone:
            return "skipped"
        whatsapp = get_whatsapp()
        if not whatsapp.configured:
            return "not_configured"
        text = ack_text(order, kind)
        try:
            wamid = await whatsapp.send_text(order.phone, text)
        except WhatsAppError as exc:
            add_event(order, "whatsapp_send_failed", "system", {"error": str(exc)})
            await session.commit()
            await _send_failed(ctx, exc)
        session.add(
            Message(
                order_id=order.id,
                phone=order.phone,
                direction=MessageDirection.OUTBOUND,
                body=text,
                external_id=wamid,
                status="sent",
            )
        )
        add_event(order, "ack_sent", "system", {"kind": kind})
        await session.commit()
        return "sent"


async def _queue_notices(ctx: dict, notices: list[tuple[int, str, str]]) -> None:
    """Queue customer notices decided by a Dropi sync: (order_id, template, reason)."""
    redis = ctx.get("redis")
    if redis is None or not notices:
        return
    bucket = int(time.time() // 900)  # one job per notice per 15-minute sync window
    for order_id, template, reason in notices:
        await redis.enqueue_job(
            "send_auto_notice",
            order_id,
            template,
            reason,
            _job_id=f"auto_notice:{order_id}:{template}:{bucket}",
        )


async def sweep_shipments(ctx: dict) -> str:
    """Sync shipment statuses from Dropi and store the report for the panel."""
    dropi = get_dropi()
    async with SessionLocal() as session:
        report = await run_sweep(session, dropi, get_whatsapp(), get_settings())
        row = await session.get(Setting, "last_sweep")
        if row is None:
            session.add(Setting(key="last_sweep", value=report))
        else:
            row.value = report
        await session.commit()
    await _queue_notices(ctx, [tuple(n) for n in report.get("notices", [])])
    log.info("sweep done (configured=%s)", dropi.configured)
    return "ok" if dropi.configured else "not_configured"


async def follow_up_notices(ctx: dict) -> str:
    """Hourly: re-send ignored novelty / office notices (24 h) and push the owner (48 h)."""
    async with SessionLocal() as session:
        done = await run_followups(session, get_settings())
    log.info("follow_up_notices: %s re-sent, %s alerts", done["resent"], done["alerts"])
    return f"resent={done['resent']} alerts={done['alerts']}"


async def dropi_keepalive(ctx: dict) -> str:
    """Every 5 minutes: renew Dropi's login before it expires so it never needs reconnecting."""
    from app.services.mcp_oauth import McpOAuth

    oauth = McpOAuth(get_settings())
    if not (await oauth.load()).get("tokens"):
        return "not_connected"
    try:
        await oauth.refresh()
    except Exception as exc:  # noqa: BLE001 - logged; the alert is raised inside refresh()
        log.warning("dropi_keepalive: %s", exc)
        return "error"
    return "ok"


async def stock_snapshot(ctx: dict) -> str:
    """Every 3 hours (and on demand): read the supplier's stock in Dropi, rate every product and
    push when one gets worse. A Dropi failure is logged, never raised past the job."""
    from app.services import stock

    dropi = get_dropi()
    if not dropi.configured:
        return "not_configured"
    settings = get_settings()
    async with SessionLocal() as session:
        try:
            rows = await stock.take_snapshot(session, dropi, settings)
        except Exception as exc:  # noqa: BLE001 - Dropi down must not retry-storm the worker
            await session.rollback()
            log.warning("stock_snapshot: %s", safe_error(exc))
            return "error"
        notified = await stock.notify_changes(
            session, settings, await stock.assess(session, settings)
        )
    log.info("stock_snapshot: %s rows, %s notified", rows, len(notified))
    return "ok"


async def sync_meta_insights(ctx: dict) -> str:
    """Hourly (and on demand): copy Meta's ad spend and delivery per campaign and day into
    `ad_spend_daily`. Not configured: "skipped", quietly. A failure is logged and raised as the
    "meta" alert (never the token); success clears the alert."""
    from app.services import meta_ads

    settings = get_settings()
    if not settings.meta_configured:
        return "skipped"
    async with SessionLocal() as session:
        try:
            rows = await meta_ads.sync(session, settings)
        except Exception as exc:  # noqa: BLE001 - Meta down must not retry-storm the worker
            await session.rollback()
            text = (str(exc) if isinstance(exc, meta_ads.MetaAdsError)
                    else f"Error inesperado al leer Meta ({type(exc).__name__})")
            log.warning("sync_meta_insights: %s", safe_error(text))
            await raise_alert("meta", safe_error(text, 200), settings=settings)
            return "error"
    await clear_alert("meta")
    log.info("sync_meta_insights: %s rows", rows)
    return "ok"


async def sync_carrier_history(ctx: dict) -> str:
    """Daily at 04:10 Bogotá (and on demand): copy Dropi's order history (carrier, city, status)
    into `carrier_outcomes` for the carrier study. Dropi is read only through the MCP. A Dropi
    error is logged and the job returns "error": it never raises past the job."""
    from app.services import carriers

    dropi = get_dropi()
    if not dropi.configured:
        return "not_configured"
    settings = get_settings()
    async with SessionLocal() as session:
        try:
            rows = await carriers.sync_history(session, dropi, settings)
        except Exception as exc:  # noqa: BLE001 - Dropi down must not retry-storm the worker
            await session.rollback()
            log.warning("sync_carrier_history: %s", safe_error(exc))
            return "error"
    carriers.reset_cache()
    log.info("sync_carrier_history: %s rows", rows)
    return "ok"


async def sync_statuses(ctx: dict) -> str:
    """Every 15 minutes: copy Dropi's status of every open order into TuyOS."""
    dropi = get_dropi()
    if not dropi.configured:
        return "not_configured"
    async with SessionLocal() as session:
        result = await sync_shipments(session, dropi, settings=get_settings())
        value = {
            "at": datetime.now(UTC).isoformat(),
            "checked": result["checked"],
            "changed": len(result["changed"]),
        }
        row = await session.get(Setting, "last_status_sync")
        if row is None:
            session.add(Setting(key="last_status_sync", value=value))
        else:
            row.value = value
        await session.commit()
    await _queue_notices(ctx, result["notices"])
    for unknown in result["unknown"]:
        log.warning("sync: unknown Dropi status %r", unknown)
    log.info("sync_statuses: %s checked, %s changed", result["checked"], len(result["changed"]))
    return "ok"


def _trace(order: Order, tool: str, args: dict, summary: str, ok: bool, started: float,
           error: str | None = None) -> None:
    """Contract 3: every call to Dropi leaves a tool_call event on the order. A failed call
    carries the (sanitized) error text in `data.error`."""
    data = {"server": "dropi", "tool": tool, "args": args, "summary": summary[:140], "ok": ok,
            "ms": int((time.monotonic() - started) * 1000)}
    if not ok and error:
        data["error"] = safe_error(error, 500)
    add_event(order, "tool_call", "dispatch", data)


CREATE_MAX_ATTEMPTS = 3
CREATE_BACKOFF = (timedelta(minutes=2), timedelta(minutes=10))


def _now() -> datetime:
    """Current UTC time; a separate function so tests can replace it."""
    return datetime.now(UTC)


def _create_retries(order: Order) -> list:
    """`dropi_create_retry` events since the order was last confirmed (confirming again
    starts the count over)."""
    events = list(order.events)
    start = 0
    for index, event in enumerate(events):
        if event.type == "status_changed" and (event.data or {}).get("to") == "confirmed":
            start = index + 1
    return [e for e in events[start:] if e.type == "dropi_create_retry"]


def _opaque_rejection(detail: str) -> bool:
    """Dropi refused without saying why (its "core rejected the request")."""
    return "core rejected" in (detail or "").lower()


def _waiting_to_retry(order: Order) -> bool:
    """True while the last `dropi_create_retry` backoff has not elapsed."""
    retries = _create_retries(order)
    if not retries:
        return False
    try:
        return datetime.fromisoformat(retries[-1].data["retry_after"]) > _now()
    except (KeyError, TypeError, ValueError):
        return False


def _auth_failed(order: Order, summary: str, tool: str, args: dict, started: float,
                 error: str) -> None:
    """The Dropi session is dead: say so once (not every minute). The status does not change."""
    last = next((e for e in reversed(order.events) if e.type != "tool_call"), None)
    if last is not None and last.type == "dropi_auth_failed":
        return  # already reported (traces of the lookups in between do not count)
    _trace(order, tool, args, summary, False, started, error=error)
    add_event(order, "dropi_auth_failed", "system", {"error": safe_error(error, 300)})


def _follow_dropi_status(order: Order, found: DropiOrder) -> list[tuple[str, str]]:
    """Move the order to what Dropi says (the single mapping lives in apply_shipment)."""
    return apply_shipment(
        order, found.status, found.tracking_code, found.carrier, found.dropi_id, source="dropi"
    )


async def _linked_ids(session, exclude_id: int) -> dict[str, str]:
    """Dropi ids already linked to a TuyOS order other than `exclude_id` -> its Shopify name."""
    rows = await session.execute(
        select(Order.dropi_order_id, Order.shopify_name).where(
            Order.dropi_order_id.is_not(None), Order.id != exclude_id
        )
    )
    return {dropi_id: name for dropi_id, name in rows}


def _link(order: Order, found: DropiOrder) -> list[tuple[str, str]]:
    """An order for this customer already exists in Dropi (Shopify uploads them on its own):
    link it instead of creating a duplicate. Returns the notices apply_shipment asks for."""
    order.dropi_order_id = found.dropi_id
    add_event(order, "dropi_linked", "dropi", {"dropi_id": found.dropi_id, "status": found.status})
    return _follow_dropi_status(order, found)


async def _recheck_pending(session, dropi, ctx: dict | None = None) -> int:
    """Orders waiting for the owner to confirm them in Dropi: move on once Dropi did."""
    query = (
        select(Order)
        .where(
            Order.status == OrderStatus.CONFIRMED,
            Order.dropi_order_id.is_not(None),
            Order.status_reason.startswith(CONFIRM_IN_DROPI),
        )
        .options(selectinload(Order.events))
    )
    waiting = list((await session.execute(query)).scalars())
    if not waiting:
        return 0
    try:
        found_orders = await dropi.get_orders([o.dropi_order_id for o in waiting])
        current = {o.dropi_id: o for o in found_orders}
    except Exception:  # noqa: BLE001
        log.warning("dispatch: could not re-check Dropi orders", exc_info=True)
        return 0
    moved = 0
    queued: list[tuple[int, str, str]] = []
    for order in waiting:
        found = current.get(order.dropi_order_id)
        if found is None or normalize(found.status) == PENDING_CONFIRMATION:
            continue
        add_event(order, "tool_call", "dispatch", {
            "server": "dropi", "tool": "get_order", "args": {"order_id": order.dropi_order_id},
            "summary": f"en Dropi: {found.status}"[:140], "ok": True, "ms": 0})
        notices = _follow_dropi_status(order, found)
        queued += [(order.id, template, reason) for template, reason in notices]
        moved += 1
    if ctx is not None and get_settings().sync_auto_notices:
        await _queue_notices(ctx, queued)
    return moved


def _risk_hold(order: Order) -> str:
    """Reason the risk rules held this order, or "" when it may ship.

    The last `risk_assessed` event decides; an owner or agent action after it is a human override.
    """
    for event in reversed(order.events):
        if event.type in ("owner_action", "agent_action"):
            return ""
        if event.type == "risk_assessed":
            return "" if event.data.get("ok", True) else str(event.data.get("reason") or "riesgo")
    return ""


async def _carrier_for(order: Order, dropi, settings, assessed: dict) -> int | str | None:
    """Carrier id to send to Dropi: never leave the choice to Dropi.

    Uses the one the risk assessment (or an earlier `carrier_selected`) already chose; otherwise
    quotes now (orders a person confirmed from needs_info / exception were never assessed) and
    records `carrier_selected`. Returns a Spanish reason (str) when no carrier can be chosen.
    """
    if assessed.get("carrier_id"):
        return assessed["carrier_id"]
    earlier = next(
        (e.data for e in reversed(order.events) if e.type == "carrier_selected"), {}
    )
    if earlier.get("carrier_id"):
        return earlier["carrier_id"]
    quote, reason = await choose_carrier(order, dropi, settings)
    if quote is None or not quote.carrier_id:
        return reason or "la cotización no trae transportadora"
    add_event(order, "carrier_selected", "system", {
        "carrier": quote.carrier, "carrier_id": quote.carrier_id,
        "cost": round(quote.cost), "trajectory": quote.trajectory,
    })
    return quote.carrier_id


async def _dispatch_one(session, dropi, settings, order: Order,
                        queued: list[tuple[int, str, str]]) -> int:
    """Link or create one confirmed order in Dropi. Returns 1 when it was linked or created."""
    count = 0
    if _waiting_to_retry(order):
        return count  # backing off after a transient failure: no calls, no trace
    phone = _national(order.phone)
    started = time.monotonic()
    try:
        existing = await dropi.find_orders(phone, order.customer_name)
    except DropiAuthError as exc:
        _auth_failed(order, f"error: {exc}", "list_orders", {"phone": phone[-4:]},
                     started, str(exc))
        return count
    except Exception as exc:  # noqa: BLE001
        # Cannot tell whether it exists: do not create (duplicates); try again next minute.
        last = order.events[-1] if order.events else None
        if not (last and last.type == "tool_call" and not last.data.get("ok", True)):
            _trace(order, "list_orders", {"phone": phone[-4:]}, f"error: {exc}", False,
                   started)
        return count
    _trace(order, "list_orders", {"phone": phone[-4:]},
           f"{len(existing)} pedido(s) recientes del cliente", True, started)
    if existing:
        live = [o for o in existing if classify(o.status) != OrderStatus.CANCELLED]
        await session.flush()  # earlier links of this run must be visible below
        linked = await _linked_ids(session, order.id)
        free = [o for o in live if o.dropi_id not in linked]
        if free:
            notices = _link(order, free[0])
            queued += [(order.id, template, reason) for template, reason in notices]
            count += 1
        elif live:
            # Every live Dropi order of this customer already belongs to another order.
            other = linked[live[0].dropi_id]
            set_status(
                order,
                OrderStatus.EXCEPTION,
                f"posible duplicado de {other} (Dropi {live[0].dropi_id}): "
                "decide si se crea",
            )
        else:
            set_status(
                order,
                OrderStatus.EXCEPTION,
                f"el pedido {existing[0].dropi_id} está cancelado en Dropi: "
                "revisa antes de crear otro",
            )
        return count

    assessed = next(
        (e.data for e in reversed(order.events) if e.type == "risk_assessed"), {}
    )
    hold = _risk_hold(order)
    if hold:
        set_status(order, OrderStatus.EXCEPTION,
                   f"{hold} · el cliente ya confirmó: decide si se despacha"[:255])
        return count
    try:
        carrier_id = await _carrier_for(order, dropi, settings, assessed)
    except (DropiUnavailable, DropiAuthError) as exc:
        # Dropi down for a moment: no exception, the next minute quotes again.
        log.warning("order %s: quote failed, retrying: %s", order.id, exc)
        return count
    if isinstance(carrier_id, str):
        set_status(
            order,
            OrderStatus.EXCEPTION,
            f"no se pudo elegir transportadora: {carrier_id}; "
            "revisa la ciudad y vuelve a confirmar"[:255],
        )
        return count
    request = build_request(order, settings, carrier_id)
    if isinstance(request, str):
        set_status(order, OrderStatus.EXCEPTION, f"no se pudo crear en Dropi: {request}")
        return count
    started = time.monotonic()
    # The full request goes into the trace so a rejection can be replayed exactly.
    args = {
        "shop_order_number": request.shop_order_number, "city": request.city,
        "department": request.department, "name": request.name,
        "surname": request.surname, "address": request.address,
        "carrier_id": request.carrier_id,
        "products": request.products, "total": request.total_order,
    }
    try:
        result = await dropi.create_order(request)
    except DropiAuthError as exc:
        _auth_failed(order, f"error: {exc}", "create_order", args, started, str(exc))
        return count
    except DropiUnavailable as exc:
        # Did Dropi create it before the connection broke? The next attempt asks
        # list_orders first and links it instead of creating a duplicate.
        attempt = len(_create_retries(order)) + 1
        error = safe_error(str(exc), 300)
        _trace(order, "create_order", args, f"error: {exc}", False, started, error=str(exc))
        if attempt < CREATE_MAX_ATTEMPTS:
            retry_after = _now() + CREATE_BACKOFF[min(attempt, len(CREATE_BACKOFF)) - 1]
            add_event(order, "dropi_create_retry", "system", {
                "attempt": attempt, "max": CREATE_MAX_ATTEMPTS, "error": error,
                "retry_after": retry_after.isoformat()})
        else:
            add_event(order, "dropi_create_failed", "system", {
                "kind": "transient", "attempts": attempt, "error": error,
                "detail": error})
            set_status(
                order,
                OrderStatus.EXCEPTION,
                f"Dropi no respondió tras {CREATE_MAX_ATTEMPTS} intentos: "
                "verifica en Dropi que no exista antes de repetir",
            )
        return count
    except DropiNoFunds as exc:
        detail = exc.detail or safe_error(str(exc), 500)
        _trace(order, "create_order", args, f"error: {exc}", False, started, error=detail)
        add_event(order, "dropi_create_failed", "system", {
            "kind": "no_funds", "error": str(exc)[:200], "detail": detail,
            "minimum": exc.minimum})
        need = f" (mínimo ${exc.minimum:,})".replace(",", ".") if exc.minimum else ""
        set_status(
            order,
            OrderStatus.EXCEPTION,
            f"Dropi sin saldo en la wallet{need}: recárgala y vuelve a confirmar",
        )
        await raise_alert(
            "dropi_wallet",
            f"Dropi pide saldo en la wallet{need} para crear {order.shopify_name}",
            settings=settings,
        )
        return count
    except DropiRejected as exc:
        detail = exc.detail or safe_error(str(exc), 500)
        _trace(order, "create_order", args, f"error: {exc}", False, started, error=detail)
        attempt = len(_create_retries(order)) + 1
        if _opaque_rejection(detail) and attempt < CREATE_MAX_ATTEMPTS:
            # "core rejected" gives no reason and has come and gone with Dropi's own
            # hiccups: try again on its own before asking the owner (nothing was created).
            retry_after = _now() + CREATE_BACKOFF[min(attempt, len(CREATE_BACKOFF)) - 1]
            add_event(order, "dropi_create_retry", "system", {
                "attempt": attempt, "max": CREATE_MAX_ATTEMPTS,
                "error": safe_error(detail, 300), "retry_after": retry_after.isoformat()})
            return count
        add_event(order, "dropi_create_failed", "system", {
            "kind": "rejected", "error": str(exc)[:200], "detail": detail,
            "attempts": attempt})
        set_status(
            order,
            OrderStatus.EXCEPTION,
            f"Dropi rechazó el pedido: {detail[:120]}. "
            "Revisa datos (ciudad, producto, dirección) y vuelve a confirmar",
        )
        return count
    except Exception as exc:  # noqa: BLE001
        # The order may or may not exist in Dropi: never retry blindly (duplicates).
        _trace(order, "create_order", args, f"error: {exc}", False, started,
               error=str(exc))
        add_event(order, "dropi_create_failed", "system", {
            "kind": "unknown", "error": safe_error(str(exc), 300),
            "detail": safe_error(str(exc), 500)})
        set_status(
            order,
            OrderStatus.EXCEPTION,
            "falló la creación en Dropi: verifica en Dropi que no exista antes de repetir",
        )
        return count
    _trace(order, "create_order", args, f"pedido {result.dropi_id} creado", True, started)
    await clear_alert("dropi_wallet")
    order.dropi_order_id = result.dropi_id
    chosen_name = next(
        (e.data.get("carrier") for e in reversed(order.events)
         if e.type == "carrier_selected"), None)
    order.carrier = assessed.get("carrier") or chosen_name or order.carrier
    add_event(order, "dropi_created", "dropi", {"dropi_id": result.dropi_id})
    apply_shipment(
        order, result.status or "PENDIENTE", dropi_id=result.dropi_id, source="dropi"
    )
    count += 1
    return count


async def dispatch_confirmed(ctx: dict) -> int:
    """Every minute: for each confirmed order, look for it in Dropi first (Shopify uploads orders
    on its own) and link it; create it only when it does not exist. Does nothing until Dropi is
    connected. Returns how many orders were created or linked."""
    dropi = get_dropi()
    if not dropi.configured:
        return 0
    settings = get_settings()
    done = 0
    async with SessionLocal() as session:
        done += await _recheck_pending(session, dropi, ctx)
        queued: list[tuple[int, str, str]] = []
        query = (
            select(Order)
            .where(Order.status == OrderStatus.CONFIRMED, Order.dropi_order_id.is_(None))
            .options(selectinload(Order.events))
        )
        ids = [o for o in (await session.execute(query.with_only_columns(Order.id))).scalars()]
        for order_id in ids:
            try:
                order = (await session.execute(
                    select(Order).where(Order.id == order_id).options(selectinload(Order.events))
                )).scalar_one()
                done += await _dispatch_one(session, dropi, settings, order, queued)
                await session.commit()
            except Exception as exc:  # noqa: BLE001
                # One bad order must not block the others (or roll back their traces).
                log.exception("dispatch_confirmed: order %s failed", order_id)
                await session.rollback()
                broken = (await session.execute(
                    select(Order).where(Order.id == order_id).options(selectinload(Order.events))
                )).scalar_one_or_none()
                if broken is not None:
                    add_event(broken, "dropi_create_failed", "system", {
                        "kind": "internal", "error": safe_error(str(exc), 300)})
                    set_status(
                        broken,
                        OrderStatus.EXCEPTION,
                        "error interno al despachar: revisa los datos del pedido "
                        "(productos, precios) y vuelve a confirmar",
                    )
                    await session.commit()
        await session.commit()
    if settings.sync_auto_notices:
        await _queue_notices(ctx, queued)
    return done


async def push_attention(ctx: dict) -> int:
    """Every minute: tell the owner's phone about orders that need a decision."""
    async with SessionLocal() as session:
        return await notify_attention(session, get_settings())


async def send_auto_notice(ctx: dict, order_id: int, template: str, reason: str = "") -> str:
    """Automatic customer notice after a shipment change (despachado, reparto, novedad, oficina)."""
    from app.services.notices import NoticeError, already_sent, send_notice
    from app.services.shipments import (
        CLOSED,
        INCIDENT_TEMPLATES,
        OFFICE_TEMPLATE,
        office_notice_due,
        recently_sent,
    )

    async with SessionLocal() as session:
        query = select(Order).where(Order.id == order_id).options(selectinload(Order.events))
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None or order.status in (*CLOSED, OrderStatus.CANCELLED):
            return "skipped"
        if template in ("pedido_despachado", "sale_a_reparto") and already_sent(order, template):
            return "already_sent"
        if template in INCIDENT_TEMPLATES and recently_sent(order, template):
            return "already_sent"  # told in the last days, by hand or by an earlier job
        if template == OFFICE_TEMPLATE and not office_notice_due(order):
            return "already_sent"  # picked up, or told recently / enough times
        try:
            await send_notice(session, get_settings(), order, template, reason, "system")
        except NoticeError as exc:
            add_event(order, "notice_failed", "system", {"template": template, "error": exc.detail})
            await session.commit()
            return f"failed: {exc.detail}"
        await session.commit()
        return "sent"


class WorkerSettings:
    functions = [
        process_new_order,
        revalidate_order,
        revalidate_waiting,
        send_confirmation,
        send_missing_info,
        remind_confirmation,
        answer_customer,
        send_ack,
        sweep_shipments,
        push_attention,
        dispatch_confirmed,
        send_auto_notice,
        sync_statuses,
        dropi_keepalive,
        follow_up_notices,
        check_health,
        stock_snapshot,
        sync_meta_insights,
        sync_carrier_history,
    ]
    # 08:00 and 19:30 Bogotá (UTC-5, no daylight saving) = 13:00 and 00:30 UTC.
    cron_jobs = [
        cron(sweep_shipments, name="sweep_morning", hour=13, minute=0),
        cron(sweep_shipments, name="sweep_evening", hour=0, minute=30),
        cron(push_attention, name="push_attention", second=0),
        cron(requeue_received, name="requeue_received",
             minute={2, 7, 12, 17, 22, 27, 32, 37, 42, 47, 52, 57}, second=15),
        cron(dispatch_confirmed, name="dispatch_confirmed", second=30),
        cron(revalidate_waiting, name="revalidate_waiting", minute=5, second=40),
        cron(sync_statuses, name="sync_statuses", minute={0, 15, 30, 45}, second=10),
        cron(dropi_keepalive, name="dropi_keepalive", minute=set(range(0, 60, 5)), second=20),
        cron(follow_up_notices, name="follow_up_notices", minute=20, second=50),
        cron(check_health, name="check_health", minute={0, 10, 20, 30, 40, 50}, second=5),
        cron(sync_meta_insights, name="sync_meta_insights", minute=25, second=45),
        cron(stock_snapshot, name="stock_snapshot", hour={0, 3, 6, 9, 12, 15, 18, 21}, minute=45,
             second=15),
        # 04:10 Bogotá (UTC-5) = 09:10 UTC
        cron(sync_carrier_history, name="sync_carrier_history", hour=9, minute=10, second=20),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = 5
