"""TuyOS MCP server: how the TuyoYa AI agents (Claude) work on TuyOS.

Exposed at /agent/<AGENT_TOKEN>/mcp (streamable HTTP). The token in the path is the only
credential, so it lives in .env and is pasted by Germán into the custom connector; with
AGENT_TOKEN empty the endpoint does not exist (404).
Agents can read orders, run the shared board (tasks, comments, approvals) and keep the
product list. On the owner's explicit order in chat they can also send an approved WhatsApp
notice to a customer (`enviar_aviso`) and confirm or cancel an order that has not shipped yet
(`cambiar_estado_pedido`). Every one of those actions is signed with the agent's name in the
order history. They never publish anything: the owner does that.
For the proactive agent (Duet): `pendientes` is the cheap check of what needs attention (with a
per-agent cursor, no network calls), `brief_diario` the compact numbers of the morning brief and
`reintentar` the retry of a failed Dropi creation, WhatsApp message or confirmation, only with
the owner's approval (same logic as the panel, in app/services/order_actions.py).
Invariants:
- 22 tools (`@mcp.tool`); their descriptions are explicit and are what the agent reads.
- Orders are read-only for agents except the explicit actions above; shipped orders cannot
  be touched.
Tests: tests/test_agent_orders.py, tests/test_agent_duet.py, tests/test_board.py
"""

import hmac
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db import SessionLocal
from app.models import Order, OrderStatus, TaskStatus
from app.queue import get_queue
from app.services import board, pending
from app.services.board import BoardError
from app.services.notices import NoticeError, recently_noticed, send_notice
from app.services.novelty import duplicate_reason, is_duplicate_link, novelty_action
from app.services.order_actions import ActionError, resend_confirmation, retry_dropi, retry_message
from app.services.orders import add_event, edit_order, set_status
from app.services.push import send_push
from app.services.review import review
from app.services.shipments import apply_shipment, queue_notices
from app.services.shopify import normalize_phone
from app.services.templates import OWNER_NOTICES

INSTRUCTIONS = """TuyOS es el centro de operaciones de TuyoYa (dropshipping contraentrega en Colombia).
Trabajas como uno de los agentes de TuyoYa AI. Reglas:
- Firma cada cambio con tu nombre de agente en el campo `agente` (ej. "Cazador de productos").
- Todo trabajo vive como tarea en el tablero. Al empezar pon la tarea en 'doing'; al terminar,
  deja el entregable (ruta del vault o enlace) y, si la tarea tiene puerta (1, 2 o 3), usa
  `pedir_aprobacion`: solo Germán aprueba lo que cuesta dinero o se publica.
- Los pedidos son de solo lectura para los agentes, salvo: el seguimiento del envío
  (`actualizar_envio`), que copia a TuyOS lo que dice Dropi, y dos acciones que SOLO se hacen
  cuando Germán lo ordena en el chat: `enviar_aviso` (plantilla aprobada de WhatsApp al cliente)
  `cambiar_estado_pedido` (confirmar o cancelar un pedido que aún no se despacha) y
  `editar_pedido` (unidades, total o dirección cuando Shopify no deja editar). Nunca las
  uses por iniciativa propia; después reporta a Germán qué hiciste y con qué pedido.
- Para revisar qué cambió usa `pendientes` en cada revisión periódica (no `listar_pedidos`): es
  barata y con `solo_nuevos` solo te trae lo que no has reportado. `brief_diario` es para el
  resumen de la mañana. `reintentar` (Dropi, mensaje o confirmación) solo con la aprobación de
  Germán, nunca por iniciativa propia.
- Responde y escribe en español."""

mcp = MCPServer(name="TuyOS", instructions=INSTRUCTIONS)


def _order_dict(order: Order, full: bool = False) -> dict[str, Any]:
    items = [
        f"{i.get('quantity', 1)} x {i.get('title', '')}"
        for i in (order.raw or {}).get("line_items", [])
    ]
    data: dict[str, Any] = {
        "id": order.id,
        "pedido": order.shopify_name,
        "estado": order.status.value,
        "motivo": order.status_reason,
        "cliente": order.customer_name,
        "ciudad": order.city,
        "departamento": order.department,
        "total": float(order.total),
        "productos": items,
        "dropi": order.dropi_order_id,
        "guia": order.tracking_code,
        "dropi_estado": order.dropi_status,
        "transportadora": order.carrier,
        "creado": order.created_at.isoformat() if order.created_at else None,
    }
    action = novelty_action(order) if "events" not in sa_inspect(order).unloaded else None
    if action is not None:
        data["novelty_action"] = action
    if full:
        data.update(
            telefono=order.phone,
            direccion=order.address1,
            barrio=order.address2,
            historial=[
                {"fecha": e.created_at.isoformat(), "tipo": e.type, "fuente": e.source}
                for e in order.events[-20:]
            ],
        )
    return data


def _agent(name: str) -> str:
    name = (name or "").strip()[:60]
    if not name or name.lower() == board.OWNER:
        raise BoardError("indica tu nombre de agente en `agente`")
    return name


@mcp.tool(description="Resumen de TuyOS: pedidos por estado, tareas por estado y lo que espera aprobación.")
async def resumen() -> dict[str, Any]:
    async with SessionLocal() as session:
        statuses = (await session.execute(select(Order.status))).scalars()
        review = await board.list_tasks(session, status=TaskStatus.REVIEW.value)
        return {
            "pedidos_por_estado": dict(Counter(s.value for s in statuses)),
            "tareas_por_estado": await board.board_counts(session),
            "esperando_aprobacion": [board.task_dict(t) for t in review],
        }


@mcp.tool(description="Lista pedidos recientes. `estado` opcional: received, validated, needs_info, "
          "awaiting_confirmation, confirmed, awaiting_guide, dispatched, in_transit, at_office, "
          "incident, returning, delivered, returned, cancelled, exception.")
async def listar_pedidos(estado: str = "", limite: int = 30) -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        query = select(Order).order_by(Order.id.desc()).limit(max(1, min(limite, 100)))
        if estado:
            try:
                query = query.where(Order.status == OrderStatus(estado))
            except ValueError as exc:
                raise BoardError(f"estado de pedido inválido '{estado}'") from exc
        return [_order_dict(o) for o in (await session.execute(query)).scalars()]


@mcp.tool(description="Pedidos con novedad de entrega (incident), cada uno con la acción exacta en "
          "`novelty_action`. Para resolver en Dropi Novedades → Solucionar (SI=reofrecer, "
          "NO=devolver) o abrir caso CAS con la transportadora.")
async def listar_novedades(agente: str) -> list[dict[str, Any]]:
    _agent(agente)
    async with SessionLocal() as session:
        query = (
            select(Order)
            .where(Order.status == OrderStatus.INCIDENT)
            .options(selectinload(Order.events))
            .order_by(Order.id)
        )
        rows = []
        for o in (await session.execute(query)).scalars():
            data = _order_dict(o)
            data["telefono"] = o.phone
            rows.append(data)
        return rows


@mcp.tool(description="Detalle de un pedido por número de Shopify (ej. '#1105') o id interno.")
async def ver_pedido(pedido: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        query = select(Order).options(selectinload(Order.events))
        ref = pedido.strip()
        if ref.isdigit():
            query = query.where(Order.id == int(ref))
        else:
            query = query.where(Order.shopify_name == "#" + ref.lstrip("#"))
        order = (await session.execute(query)).scalar_one_or_none()
        if order is None:
            raise BoardError(f"no encontré el pedido {pedido}")
        return _order_dict(order, full=True)


async def _find_order(session: Any, ref: str) -> Order | None:
    """By Shopify number (#1105), Dropi order id, tracking number or customer phone."""
    ref = ref.strip()
    base = select(Order).options(selectinload(Order.events)).order_by(Order.id.desc()).limit(1)
    candidates = []
    if ref.startswith("#"):
        candidates.append(Order.shopify_name == ref)
    else:
        candidates += [Order.dropi_order_id == ref, Order.tracking_code == ref]
        phone = normalize_phone(ref)
        if phone:
            candidates.append(Order.phone == phone)
        if ref.isdigit() and len(ref) <= 5:
            candidates.append(Order.shopify_name == "#" + ref)
    for condition in candidates:
        order = (await session.execute(base.where(condition))).scalar_one_or_none()
        if order is not None:
            return order
    return None


@mcp.tool(description="Copia a TuyOS el estado de envío que muestra Dropi para un pedido. `pedido`: número de Shopify (#1105), id de pedido Dropi, guía o celular del cliente. `estado_dropi`: el texto de Dropi tal cual (GUIA_GENERADA, DESPACHADA, EN REPARTO, NOVEDAD, INTENTO DE ENTREGA, ENTREGADO, DEVOLUCION...). `novedad`: el detalle de la novedad si lo hay. TuyOS entiende los ~200 estados de Dropi (PENDIENTE = esperando guía, DEVOLUCION EN TRANSITO = en devolución...) y avisa solo al cliente cuando sale despachado, sale a reparto o hay novedad, una vez por cambio.")
async def actualizar_envio(
    agente: str,
    pedido: str,
    estado_dropi: str,
    guia: str = "",
    transportadora: str = "",
    dropi_id: str = "",
    novedad: str = "",
) -> dict[str, Any]:
    _agent(agente)
    async with SessionLocal() as session:
        order = await _find_order(session, pedido)
        if order is None and dropi_id:
            order = await _find_order(session, dropi_id)
        if order is None:
            raise BoardError(f"no encontré en TuyOS el pedido {pedido}")
        notices = apply_shipment(
            order, estado_dropi, guia or None, transportadora or None, dropi_id or None,
            novedad, source="agente",
        )
        await session.commit()
        await queue_notices(get_queue(), order, notices)
        data = _order_dict(order)
        data["avisos_en_cola"] = [t for t, _ in notices]
        return data


NOTICE_HELP = ", ".join(OWNER_NOTICES)
# Orders an agent may still confirm or cancel: nothing shipped, nothing closed.
SHIPPED_OR_CLOSED = (
    OrderStatus.DELIVERED,
    OrderStatus.RETURNED,
    OrderStatus.CANCELLED,
    OrderStatus.TEST,
    OrderStatus.AWAITING_GUIDE,
    OrderStatus.DISPATCHED,
    OrderStatus.IN_TRANSIT,
    OrderStatus.AT_OFFICE,
    OrderStatus.INCIDENT,
    OrderStatus.RETURNING,
)


@mcp.tool(description="Envía al cliente una plantilla de WhatsApp aprobada (funciona fuera de las 24 h). "
          "SOLO cuando Germán lo ordene en el chat. `plantilla`: " + NOTICE_HELP + ". `motivo` es "
          "obligatorio solo en novedad_entrega. Rechaza repetir la misma plantilla al mismo pedido "
          "en los últimos 30 minutos.")
async def enviar_aviso(
    agente: str, pedido: str, plantilla: str, motivo: str = ""
) -> dict[str, Any]:
    name = _agent(agente)
    async with SessionLocal() as session:
        order = await _find_order(session, pedido)
        if order is None:
            raise BoardError(f"no encontré en TuyOS el pedido {pedido}")
        if recently_noticed(order, plantilla, minutes=30):
            raise BoardError(
                f"ya se envió '{plantilla}' al pedido {order.shopify_name} hace menos de 30 minutos"
            )
        try:
            wamid = await send_notice(
                session, get_settings(), order, plantilla, motivo, source="agente"
            )
        except NoticeError as exc:
            await session.commit()  # keeps a whatsapp_send_failed event, if any
            raise BoardError(exc.detail) from exc
        add_event(order, "agent_action", "agente",
                  {"agente": name, "action": "aviso", "template": plantilla})
        await session.commit()
        data = _order_dict(order)
        data.update(aviso=plantilla, whatsapp_id=wamid)
        return data


@mcp.tool(description="Confirma o cancela un pedido que todavía NO se despacha. SOLO cuando Germán "
          "lo ordene en el chat. `accion`: confirmar o cancelar. `motivo` queda en el historial. "
          "No toca pedidos despachados, en oficina, con novedad ni cerrados, ni crea nada en Dropi.")
async def cambiar_estado_pedido(
    agente: str, pedido: str, accion: str, motivo: str = ""
) -> dict[str, Any]:
    name = _agent(agente)
    action = accion.strip().lower()
    if action not in ("confirmar", "cancelar"):
        raise BoardError("`accion` debe ser 'confirmar' o 'cancelar'")
    note = motivo.strip()[:255]
    async with SessionLocal() as session:
        order = await _find_order(session, pedido)
        if order is None:
            raise BoardError(f"no encontré en TuyOS el pedido {pedido}")
        # Cancelled before Dropi ever had it: the owner can bring it back (same rule as the panel).
        reopening = (
            action == "confirmar"
            and order.status == OrderStatus.CANCELLED
            and not order.dropi_order_id
        )
        if order.status in SHIPPED_OR_CLOSED and not reopening:
            duplicate = None
            if action == "cancelar" and order.status not in EDIT_CLOSED:
                duplicate = await is_duplicate_link(session, order)
            if duplicate is None:
                raise BoardError(
                    f"el pedido {order.shopify_name} está en '{order.status.value}' y ya no "
                    "admite esta acción"
                )
            note = duplicate_reason(duplicate, order)
        label = f"{name}: {note}" if note else f"{action} por {name}"
        if action == "cancelar":
            set_status(order, OrderStatus.CANCELLED, label, "agente")
        else:
            result = review(order, get_settings(), source="agente")
            if result != OrderStatus.VALIDATED:
                await session.commit()
                raise BoardError(
                    f"datos incompletos o zona bloqueada: {order.status_reason}"
                )
            set_status(order, OrderStatus.CONFIRMED, label, "agente")
        add_event(order, "agent_action", "agente",
                  {"agente": name, "action": action, "note": note})
        await session.commit()
        return _order_dict(order)


# A shipped order can still be corrected (the Dropi order may differ from Shopify's);
# only finished orders are frozen.
EDIT_CLOSED = (
    OrderStatus.DELIVERED,
    OrderStatus.RETURNED,
    OrderStatus.CANCELLED,
    OrderStatus.TEST,
)


@mcp.tool(description="Corrige unidades, total o dirección de un pedido cuando Shopify no deja "
          "editarlo (contraentrega con pago pendiente). SOLO cuando Germán lo ordene en el chat. "
          "Deja vacío (o 0) lo que no cambia. No toca Dropi: si el pedido ya está allá, "
          "corrígelo también en Dropi. El cambio se conserva aunque Shopify reenvíe el pedido.")
async def editar_pedido(
    agente: str,
    pedido: str,
    unidades: int = 0,
    total: float = 0,
    direccion: str = "",
    barrio: str = "",
    motivo: str = "",
) -> dict[str, Any]:
    name = _agent(agente)
    async with SessionLocal() as session:
        order = await _find_order(session, pedido)
        if order is None:
            raise BoardError(f"no encontré en TuyOS el pedido {pedido}")
        if order.status in EDIT_CLOSED:
            raise BoardError(f"el pedido {order.shopify_name} está en '{order.status.value}'")
        if unidades < 0 or total < 0:
            raise BoardError("unidades y total no pueden ser negativos")
        changes = {"quantity": unidades, "total": total,
                   "address1": direccion.strip()[:255], "address2": barrio.strip()[:255]}
        try:
            edit_order(order, changes, "agente", f"{name}: {motivo}".strip(": "))
        except ValueError as exc:
            raise BoardError(str(exc)) from exc
        await session.commit()
        data = _order_dict(order, full=True)
        data.pop("historial", None)
        return data


@mcp.tool(description="Lista tareas del tablero. Filtros opcionales: estado (todo, doing, review, "
          "done, rejected), responsable, producto.")
async def listar_tareas(
    estado: str = "", responsable: str = "", producto: str = "", limite: int = 50
) -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        items = await board.list_tasks(
            session, estado or None, responsable or None, producto or None, limite
        )
        return [board.task_dict(t) for t in items]


@mcp.tool(description="Detalle de una tarea con sus comentarios.")
async def ver_tarea(id: int) -> dict[str, Any]:
    async with SessionLocal() as session:
        return board.task_dict(await board.get_task(session, id), with_comments=True)


@mcp.tool(description="Crea una tarea. `puerta`: 0 ninguna, 1 producto, 2 creativos, 3 presupuesto. "
          "`responsable`: nombre del agente o 'german'.")
async def crear_tarea(
    agente: str,
    titulo: str,
    descripcion: str = "",
    departamento: str = "",
    responsable: str = "",
    puerta: int = 0,
    producto: str = "",
) -> dict[str, Any]:
    async with SessionLocal() as session:
        task = await board.create_task(
            session, _agent(agente), titulo, descripcion, departamento, responsable, puerta, producto
        )
        await session.commit()
        return board.task_dict(await board.get_task(session, task.id), with_comments=True)


@mcp.tool(description="Actualiza una tarea: estado (todo, doing, review, done, rejected), "
          "comentario, entregable (ruta del vault o enlace), responsable. Las tareas con puerta "
          "no se pueden cerrar: usa pedir_aprobacion.")
async def actualizar_tarea(
    agente: str,
    id: int,
    estado: str = "",
    comentario: str = "",
    entregable: str = "",
    responsable: str = "",
) -> dict[str, Any]:
    async with SessionLocal() as session:
        task = await board.get_task(session, id)
        await board.update_task(
            session,
            task,
            _agent(agente),
            estado or None,
            comentario,
            deliverable=entregable or None,
            assignee=responsable or None,
        )
        await session.commit()
        return board.task_dict(await board.get_task(session, id), with_comments=True)


@mcp.tool(description="Deja la tarea 'para aprobar' por Germán con su entregable y un resumen corto "
          "que él pueda decidir desde el celular. Le llega una notificación.")
async def pedir_aprobacion(agente: str, id: int, entregable: str, resumen: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        task = await board.get_task(session, id)
        await board.update_task(
            session,
            task,
            _agent(agente),
            TaskStatus.REVIEW.value,
            f"Para aprobar: {resumen}",
            deliverable=entregable,
            assignee=board.OWNER,
        )
        await session.commit()
        task = await board.get_task(session, id)
        title = board.GATE_NAMES.get(task.gate) or "Para aprobar"
        await send_push(
            session,
            get_settings(),
            {"title": f"{title}: {task.title}"[:120], "body": resumen[:200], "url": "/tablero"},
        )
        return board.task_dict(task, with_comments=True)


@mcp.tool(description="Agrega un comentario o avance a una tarea.")
async def comentar_tarea(agente: str, id: int, comentario: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        task = await board.get_task(session, id)
        await board.add_comment(session, task, _agent(agente), comentario)
        await session.commit()
        return board.task_dict(await board.get_task(session, id), with_comments=True)


@mcp.tool(description="Termómetro de stock por producto: días de operación que quedan con el stock "
          "del proveedor en Dropi, nivel y acción sugerida.")
async def ver_stock() -> dict[str, Any]:
    from app.services import stock

    async with SessionLocal() as session:
        return await stock.assess(session, get_settings())


@mcp.tool(description="Métricas reales del negocio por producto y en total (solo lectura): ventas "
          "de Shopify, resultado de Dropi (entregados, devoluciones, en camino) y gasto de Meta, con "
          "CPA efectivo, ganancia real y proyectada y un veredicto por producto. `desde` y `hasta` "
          "(AAAA-MM-DD, hora de Bogotá); vacíos = últimos 7 días.")
async def ver_metricas(desde: str = "", hasta: str = "") -> dict[str, Any]:
    from app.services import metrics
    from app.services.meta_ads import today_bogota

    try:
        start, end = metrics.parse_range(desde.strip() or None, hasta.strip() or None,
                                         today_bogota())
    except ValueError as exc:
        raise BoardError(str(exc)) from exc
    async with SessionLocal() as session:
        return await metrics.compute(session, get_settings(), start, end)


@mcp.tool(description="Estudio de transportadoras (solo lectura): ranking por probabilidad de entrega "
          "real (suavizada), devoluciones, novedades, oficina, días y flete, con un veredicto por "
          "transportadora, la mejor por departamento y la política de elección vigente.")
async def ver_transportadoras() -> dict[str, Any]:
    from app.services import carriers

    async with SessionLocal() as session:
        return await carriers.compute_report(session, get_settings())


@mcp.tool(description="La forma barata de saber qué necesita atención de Germán, en una sola "
          "pasada y sin llamar a Dropi: excepciones (comprador riesgoso, posible duplicado), "
          "novedades con su acción exacta, pedidos en oficina, pedidos sin respuesta hace más de "
          "24 h, mensajes de WhatsApp fallidos, pedidos que Dropi no creó, stock crítico o en "
          "riesgo y tareas esperando su aprobación. Cada ítem trae `clave`, `prioridad` (alta, "
          "media, baja), `resumen`, `accion_sugerida` y `herramienta` (la de TuyOS que usarías; "
          "vacía si se hace en Dropi o lo hace Germán). Úsala en cada revisión periódica en vez de "
          "listar_pedidos. Con `solo_nuevos` (por defecto) devuelve solo lo que no le habías "
          "reportado a este `agente` y recuerda lo reportado; con solo_nuevos=false devuelve "
          "todo y no mueve esa memoria. `abiertos` y `por_tipo` cuentan todo lo abierto.")
async def pendientes(agente: str = "Duet", solo_nuevos: bool = True) -> dict[str, Any]:
    name = _agent(agente)
    async with SessionLocal() as session:
        return await pending.report(session, get_settings(), name, solo_nuevos)


@mcp.tool(description="Reintenta algo que falló. SOLO cuando Germán lo aprueba en el chat (o en "
          "Duet); nunca por iniciativa propia. `que`: 'dropi' (Dropi no creó el pedido: lo vuelve "
          "a confirmado y TuyOS lo crea sin duplicar), 'mensaje' (reenvía el último WhatsApp "
          "fallido del pedido: avisos y confirmación) o 'confirmacion' (revisa los datos y vuelve "
          "a mandar la confirmación al cliente). Misma lógica que los botones del panel; no toca "
          "pedidos despachados ni cerrados. Queda firmado con tu nombre en el historial. "
          "`pedido`: número de Shopify (#1105), id de Dropi, guía o celular.")
async def reintentar(agente: str, pedido: str, que: str) -> dict[str, Any]:
    name = _agent(agente)
    kind = que.strip().lower()
    if kind not in ("dropi", "mensaje", "confirmacion"):
        return {"ok": False, "mensaje": "`que` debe ser 'dropi', 'mensaje' o 'confirmacion'"}
    async with SessionLocal() as session:
        order = await _find_order(session, pedido)
        if order is None:
            return {"ok": False, "mensaje": f"no encontré en TuyOS el pedido {pedido}"}
        label = order.shopify_name
        try:
            if kind == "dropi":
                retry_dropi(order, agent=name)
                await session.commit()
                done = (f"el pedido {label} volvió a 'confirmado': TuyOS lo crea en Dropi en "
                        "menos de un minuto (antes pregunta si ya existe)")
            elif kind == "confirmacion":
                await resend_confirmation(session, order, get_settings(), get_queue(), name)
                done = f"confirmación de {label} en cola: sale al cliente en breve"
            else:
                await session.refresh(order, ["messages"])
                done = f"{label}: " + await retry_message(
                    session, order, get_settings(), get_queue(), name
                )
        except ActionError as exc:
            return {"ok": False, "mensaje": f"{label}: {exc.detail}"}
        return {"ok": True, "mensaje": done}


def _day_of(moment: datetime) -> str:
    """Bogotá calendar date (ISO) of a stored moment (naive means UTC)."""
    from app.services.meta_ads import BOGOTA

    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment.astimezone(BOGOTA).date().isoformat()


def _bogota_day(day: date) -> tuple[datetime, datetime]:
    from app.services.meta_ads import BOGOTA

    start = datetime(day.year, day.month, day.day, tzinfo=BOGOTA).astimezone(UTC)
    return start, start + timedelta(days=1)


@mcp.tool(description="Números compactos para el resumen de la mañana, en una sola llamada y sin "
          "red: hoy y ayer (hora de Bogotá) con pedidos creados, confirmados, despachados, "
          "entregados y devueltos; novedades abiertas; pendientes de prioridad alta; últimos 7 "
          "días con ganancia real, ventas efectivas (entregadas), gasto de Meta, ROAS real vs el "
          "de Meta y el veredicto por producto; y el stock de los productos en riesgo, crítico o "
          "agotado con sus días restantes. No trae listas de pedidos: para el detalle usa "
          "pendientes.")
async def brief_diario() -> dict[str, Any]:
    from app.models import OrderEvent
    from app.services import metrics, stock
    from app.services.meta_ads import today_bogota

    settings = get_settings()
    now = datetime.now(UTC)
    today = today_bogota(now)
    days = {"hoy": today, "ayer": today - timedelta(days=1)}
    low, _ = _bogota_day(days["ayer"])
    _, high = _bogota_day(today)
    moves = {"confirmed": "confirmados", "dispatched": "despachados", "in_transit": "despachados",
             "delivered": "entregados", "returned": "devueltos"}
    async with SessionLocal() as session:
        created = (await session.execute(
            select(Order.id, Order.created_at)
            .where(Order.created_at >= low, Order.created_at < high, Order.is_test.is_(False))
        )).all()
        events = (await session.execute(
            select(OrderEvent.order_id, OrderEvent.created_at, OrderEvent.data)
            .join(Order, Order.id == OrderEvent.order_id)
            .where(OrderEvent.type == "status_changed", OrderEvent.created_at >= low,
                   OrderEvent.created_at < high, Order.is_test.is_(False))
        )).all()
        seen: dict[tuple[str, str], set[int]] = {}
        for order_id, at, data in events:
            word = moves.get((data or {}).get("to"))
            if word:
                seen.setdefault((_day_of(at), word), set()).add(order_id)
        resumen_dias = {}
        for label, day in days.items():
            iso = day.isoformat()
            row = {"fecha": iso, "pedidos_creados": sum(1 for _, at in created
                                                       if _day_of(at) == iso)}
            row.update({w: len(seen.get((iso, w), ())) for w in
                        ("confirmados", "despachados", "entregados", "devueltos")})
            resumen_dias[label] = row
        novedades = len((await session.execute(
            select(Order.id).where(Order.status == OrderStatus.INCIDENT)
        )).all())
        items = await pending.build(session, settings, now)
        data = await metrics.compute(session, settings, today - timedelta(days=6), today, now)
        assessment = await stock.assess(session, settings, now)
    totals = data["totals"]
    return {
        **resumen_dias,
        "novedades_abiertas": novedades,
        "pendientes_alta": sum(1 for i in items if i["prioridad"] == "alta"),
        "ultimos_7_dias": {
            "desde": data["period"]["from"], "hasta": data["period"]["to"],
            "ganancia_real": totals["profit_real"],
            "ventas_efectivas": totals["revenue_delivered"],
            "gasto_meta": totals["spend"],
            "roas_real": totals["roas_real"],
            "roas_meta": totals["meta_roas"],
            "productos": [
                {"producto": p["name"], "veredicto": p["verdict"], "ganancia_real": p["profit_real"]}
                for p in data["products"] if p["verdict"] != "sin datos"
            ],
        },
        "stock": [
            {"producto": p["name"], "nivel": p["level"], "dias_restantes": p["days_left"],
             "unidades": p["stock"]}
            for p in assessment["products"] if p["level"] in stock.BAD
        ],
        "revisado_en": now.isoformat(),
    }


@mcp.tool(description="Lista los productos con su etapa y datos.")
async def listar_productos() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        return [board.product_dict(p) for p in await board.list_products(session)]


@mcp.tool(description="Crea o actualiza un producto por nombre. `etapa`: idea, shortlist, aprobado, "
          "en_produccion, activo, pausado, descartado.")
async def guardar_producto(
    agente: str,
    nombre: str,
    etapa: str = "",
    dropi_product_id: int = 0,
    shopify_handle: str = "",
    ruta_vault: str = "",
    notas: str = "",
) -> dict[str, Any]:
    _agent(agente)
    async with SessionLocal() as session:
        product = await board.set_product(
            session,
            nombre,
            stage=etapa or None,
            dropi_product_id=dropi_product_id or None,
            shopify_handle=shopify_handle or None,
            vault_path=ruta_vault or None,
            notes=notas or None,
        )
        await session.commit()
        return board.product_dict(product)


mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


class AgentGate:
    """ASGI middleware: /agent/<token>/mcp → the MCP app; anything else → the API."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope["type"] in ("http", "websocket") else ""
        if not path.startswith("/agent/"):
            await self.app(scope, receive, send)
            return
        token = get_settings().agent_token
        parts = path.split("/", 3)  # ['', 'agent', '<token>', 'mcp...']
        given = parts[2] if len(parts) > 2 else ""
        if not token or not hmac.compare_digest(given.encode(), token.encode()):
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"not found"})
            return
        rest = "/" + (parts[3] if len(parts) > 3 else "")
        await mcp_app({**scope, "path": rest, "raw_path": rest.encode(), "root_path": ""},
                      receive, send)
