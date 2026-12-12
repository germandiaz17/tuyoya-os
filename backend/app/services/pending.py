"""What needs the owner's attention, in one cheap pass (for the proactive agent Duet).

Why: Duet checks TuyOS every few hours and every check costs Claude usage. One call returns the
open items, prioritized, and (with the cursor) only the ones it has not reported yet.
How: `build` reads orders, failed WhatsApp messages, stored stock snapshots and board tasks
waiting for approval; no Dropi, MCP or network calls. `since_last` keeps, per agent, the keys
already reported in the `agent_seen:<agent>` setting.
Invariants:
- Every item has a stable `clave`; an item that disappears and comes back is new again.
- Order: alta, media, baja; inside each, oldest first.
- Reading without the cursor (`mark=False`) never changes the stored keys.
Tests: tests/test_agent_duet.py
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import (
    Message,
    MessageDirection,
    Order,
    OrderStatus,
    Setting,
    Task,
    TaskStatus,
)
from app.services import stock
from app.services.conversations import CLOSED
from app.services.novelty import duplicate_reason, is_duplicate_link, novelty_action
from app.services.order_actions import failed_in_dropi, failed_message
from app.services.order_actions import retriable as can_retry

SEEN_PREFIX = "agent_seen:"
STALE_AFTER = timedelta(hours=24)  # waiting for the customer this long: the owner should look
FAILED_WINDOW = timedelta(days=7)  # older failed messages are history, not pending
RANK = {"alta": 0, "media": 1, "baja": 2}
WATCHED = (
    OrderStatus.EXCEPTION,
    OrderStatus.INCIDENT,
    OrderStatus.AT_OFFICE,
    OrderStatus.NEEDS_INFO,
    OrderStatus.AWAITING_CONFIRMATION,
)
STOCK_PRIORITY = {"out": "alta", "critical": "alta", "risk": "media"}


def _aware(moment: datetime | None, default: datetime) -> datetime:
    if moment is None:
        return default
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _since(order: Order, now: datetime) -> datetime:
    """When the order last changed: its newest event, else its last update."""
    moments = [_aware(e.created_at, now) for e in order.events[-1:]]
    moments.append(_aware(order.updated_at or order.created_at, now))
    return max(moments)


def _item(
    key: str, priority: str, kind: str, summary: str, action: str, tool: str,
    order: Order | None = None, since: datetime | None = None,
) -> dict[str, Any]:
    return {
        "clave": key,
        "prioridad": priority,
        "tipo": kind,
        "pedido": order.shopify_name if order else None,
        "cliente": (order.customer_name or None) if order else None,
        "resumen": summary,
        "accion_sugerida": action,
        "herramienta": tool,
        "desde": since.isoformat() if since else None,
    }


def _incident(order: Order, since: datetime, now: datetime) -> dict[str, Any]:
    info = novelty_action(order, now) or {}
    action = info.get("action", "revisar")
    steps = {
        "reofrecer": ("En Dropi: Novedades → Solucionar (SI, reofrecer)", ""),
        "devolver": ("En Dropi: Novedades → Solucionar (NO, devolver)", ""),
        "caso_cas": ("Abrir caso CAS con la transportadora (texto en `novelty_action`)", ""),
        "esperar": ("Esperar la respuesta del cliente; si pasa un día, reenviar o llamar",
                    "enviar_aviso"),
        "revisar": ("Revisar la conversación y decidir con Germán", "enviar_aviso"),
    }
    suggestion, tool = steps.get(action, steps["revisar"])
    return _item(
        f"pedido:{order.id}:incident:{action}", "alta", "novedad",
        f"Novedad de entrega: {info.get('hint', 'revisar')}", suggestion, tool, order, since,
    )


async def _order_items(session: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    query = (
        select(Order)
        .where(Order.status.in_(WATCHED), Order.is_test.is_(False))
        .options(selectinload(Order.events))
    )
    items: list[dict[str, Any]] = []
    for order in (await session.execute(query)).scalars():
        since = _since(order, now)
        status = order.status
        if status == OrderStatus.EXCEPTION:
            if failed_in_dropi(order) and not order.dropi_order_id:
                items.append(_item(
                    f"pedido:{order.id}:dropi_failed", "alta", "dropi_fallido",
                    f"Dropi no creó el pedido: {order.status_reason or 'sin detalle'}",
                    "Revisar el detalle y, con aprobación de Germán, reintentar en Dropi",
                    "reintentar", order, since,
                ))
                continue
            reason = order.status_reason or "requiere decisión"
            other = await is_duplicate_link(session, order)
            if other is not None:
                reason = duplicate_reason(other, order)
            items.append(_item(
                f"pedido:{order.id}:exception", "alta", "excepcion",
                f"Excepción: {reason}",
                "Decidir con Germán: confirmar o cancelar el pedido", "cambiar_estado_pedido",
                order, since,
            ))
        elif status == OrderStatus.INCIDENT:
            items.append(_incident(order, since, now))
        elif status == OrderStatus.AT_OFFICE:
            warned = any(
                e.type == "notice_sent" and (e.data or {}).get("template") == "pedido_en_oficina"
                for e in order.events
            )
            items.append(_item(
                f"pedido:{order.id}:at_office", "media", "en_oficina",
                f"En oficina de {order.carrier or 'la transportadora'} ({order.city})",
                "Esperar a que el cliente recoja; si pasan días, llamarlo" if warned
                else "Avisar al cliente que lo recoja en la oficina",
                "" if warned else "enviar_aviso", order, since,
            ))
        elif now - since >= STALE_AFTER:
            hours = int((now - since).total_seconds() // 3600)
            key = status.value
            waiting = ("faltan datos del cliente" if status == OrderStatus.NEEDS_INFO
                       else "esperando su confirmación")
            items.append(_item(
                f"pedido:{order.id}:{key}", "media", "sin_respuesta",
                f"Sin respuesta hace {hours} h: {waiting}",
                "Escribirle de nuevo o llamarlo", "enviar_aviso", order, since,
            ))
    return items


async def _message_items(session: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    query = (
        select(Order)
        .join(Message, Message.order_id == Order.id)
        .where(
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == "failed",
            Message.created_at >= now - FAILED_WINDOW,
            Order.status.not_in(CLOSED),
        )
        .options(selectinload(Order.messages))
        .distinct()
    )
    items = []
    for order in (await session.execute(query)).scalars():
        message = failed_message(order)
        if message is None:
            continue
        what = message.template or "texto libre"
        retriable = can_retry(message.template)
        items.append(_item(
            f"mensaje:{message.id}:failed", "media", "mensaje_fallido",
            f"Falló el envío de WhatsApp ({what}) al cliente",
            "Con aprobación de Germán, reintentar el envío" if retriable
            else "Responderle desde el chat",
            "reintentar" if retriable else "", order, _aware(message.created_at, now),
        ))
    return items


async def _stock_items(session: AsyncSession, settings: Settings, now: datetime) -> list[
    dict[str, Any]
]:
    assessment = await stock.assess(session, settings, now)
    taken = assessment.get("taken_at")
    since = datetime.fromisoformat(taken) if taken else now
    items = []
    for product in assessment["products"]:
        level = product["level"]
        if level not in STOCK_PRIORITY:
            continue
        days = product["days_left"]
        left = "agotado" if level == "out" else (
            f"quedan {product['stock']} u." + (f" (~{days} días)" if days is not None else ""))
        items.append(_item(
            f"stock:{product['key']}:{level}", STOCK_PRIORITY[level], "stock",
            f"Stock de {product['name']}: {stock.LABELS[level].lower()}, {left}",
            product["action"], "ver_stock", None, since,
        ))
    return items


async def _task_items(session: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    query = select(Task).where(Task.status == TaskStatus.REVIEW).order_by(Task.updated_at)
    return [
        _item(
            f"tarea:{task.id}:review", "media", "tarea",
            f"Tarea para aprobar: {task.title}",
            "Germán la revisa y aprueba en el tablero", "", None,
            _aware(task.updated_at or task.created_at, now),
        )
        for task in (await session.execute(query)).scalars()
    ]


async def build(
    session: AsyncSession, settings: Settings, now: datetime | None = None
) -> list[dict[str, Any]]:
    """All open items, alta first and oldest first inside each priority."""
    now = now or datetime.now(UTC)
    items = [
        *await _order_items(session, now),
        *await _message_items(session, now),
        *await _stock_items(session, settings, now),
        *await _task_items(session, now),
    ]
    items.sort(key=lambda i: (RANK[i["prioridad"]], i["desde"] or ""))
    return items


def counts(items: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(i["tipo"] for i in items))


def seen_key(agent: str) -> str:
    return f"{SEEN_PREFIX}{agent}"[:64]  # settings.key is String(64)


async def report(
    session: AsyncSession,
    settings: Settings,
    agent: str,
    only_new: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The tool's payload. With `only_new` it returns the items not reported to this agent yet
    and stores the current keys; without it, everything and the cursor stays as it was."""
    now = now or datetime.now(UTC)
    items = await build(session, settings, now)
    payload: dict[str, Any] = {}
    if only_new:
        row = await session.get(Setting, seen_key(agent))
        before = set((row.value or {}).get("keys", [])) if row else set()
        payload["nuevos"] = [i for i in items if i["clave"] not in before]
        value = {"keys": [i["clave"] for i in items], "at": now.isoformat()}
        if row is None:
            session.add(Setting(key=seen_key(agent), value=value))
        else:
            row.value = value
        await session.commit()
    else:
        payload["items"] = items
    payload.update(abiertos=len(items), por_tipo=counts(items), revisado_en=now.isoformat())
    return payload
