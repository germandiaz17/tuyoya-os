"""Chat assistant (Claude): a tool-using agent that reads customer replies and answers them.

The model never decides whether an order ships. It can only:
1. read and fix the delivery data the customer wrote (`actualizar_datos_entrega`),
2. look things up in Dropi through its MCP (city coverage, shipping quote, status of THIS order),
3. record that the customer clearly said yes (`confirmar_pedido`), asked to cancel
   (`solicitar_cancelacion`) or needs a person (`pasar_a_humano`).
The validation and risk rules decide the order's status from the resulting data; cancelling is
always a human decision.
Invariants:
- 7 tools, 3 of them backed by Dropi (offered only when Dropi is on); the tool descriptions
  in `TOOLS` are sent to the model as written.
- Every tool call is traced on the order as a `tool_call` event; `execute_tool` never raises.
- Confirming from VALIDATED runs risk.assess first: R3/R4 can still send the order to exception.
- The shipping freight is internal: tool answers tell the model not to quote it.
On failure: a tool error goes back to the model as text; the order data is not changed.
Tests: tests/test_assistant.py, tests/test_assistant_tools.py
"""

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from csv import reader as csv_reader
from dataclasses import dataclass, field
from typing import Any

import anthropic

from app.config import Settings, get_settings
from app.models import Message, MessageDirection, Order, OrderStatus
from app.services.conversations import SHIPPING, note_shipping_reply
from app.services.dropi_mcp import DropiMcpSession
from app.services.orders import add_event, edit_order, set_status
from app.services.review import facts_of, missing_for, review
from app.services.risk import assess, dropi_products
from app.services.validation import Outcome, fold, validate

log = logging.getLogger(__name__)

HISTORY_LIMIT = 20
MAX_REPLY_CHARS = 700
MAX_ROUNDS = 6
MAX_TOOL_TEXT = 1500

BUSINESS = """Eres el asistente de WhatsApp de TuyoYa, una tienda online colombiana que vende \
con pago contraentrega (el cliente paga al recibir). Tu objetivo es que cada pedido llegue: \
que la dirección esté completa y correcta para la transportadora."""

SYSTEM = f"""{BUSINESS}

Tu respuesta final de texto es el mensaje de WhatsApp que recibirá el cliente. Antes de \
escribirla, usa las herramientas que necesites.

Reglas del mensaje:
- Español colombiano, cálido y breve: máximo 3 frases cortas. Tutea al cliente. Máximo un emoji.
- No saludes: la conversación ya está abierta.
- Si faltan datos, pídelos de forma concreta (por ejemplo: "¿Me regalas el barrio y el número \
de la casa?"). Agradece lo que ya envió.
- Si el cliente hizo una pregunta, respóndela solo con información del pedido o de las \
herramientas. Si no la sabes (por ejemplo, la fecha exacta de entrega), di que un asesor le \
confirmará, y retoma lo que falta.
- Nunca prometas descuentos, regalos, fechas exactas ni cambios de producto o precio. No hables \
de costos internos (flete, proveedor, márgenes).
- Responde solo con el texto del mensaje. Si no hace falta responder nada, devuelve texto vacío.

Reglas de las herramientas:
- Datos de entrega: cuando el cliente dé o corrija nombre, dirección, barrio, ciudad o \
departamento, llama a `actualizar_datos_entrega` con el valor COMPLETO resultante de cada campo \
(no solo el fragmento nuevo; si la dirección es "Calle 10" y escribe "# 20-30", envía \
"Calle 10 # 20-30"). Si da solo su apellido, combínalo con el nombre actual. \
La dirección es calle/carrera con número (o manzana y casa, o vereda/finca/km). \
El barrio, apartamento/torre y referencias van juntos en `barrio_apto_referencias`. \
Envía únicamente lo que el cliente dijo; nunca inventes datos.
- `confirmar_pedido`: SOLO si el pedido está esperando confirmación y el cliente dice \
claramente que sí lo quiere ("sí", "confirmo", "ok sí lo necesito", "dale"). Con dudas, preguntas \
o un "ok" ambiguo, NO confirmes: responde y recuérdale que puede confirmar escribiendo "sí" o \
tocando el botón *Sí, confirmo*.
- `solicitar_cancelacion`: si el cliente dice que ya no quiere el pedido. Tú no cancelas: un \
asesor decide. Avísale que un asesor lo revisará.
- `pasar_a_humano`: si el cliente pide hablar con una persona, está molesto, quiere cambiar \
dirección o recoger un pedido ya despachado, o plantea algo que no puedes resolver.
- Herramientas de Dropi (si están disponibles): `buscar_ciudad` y `cotizar_envio` para saber si \
hay cobertura en la ciudad del cliente; `estado_envio` para contestar "¿dónde va mi pedido?" con \
datos reales (estado y guía). Si el pedido aún no existe en Dropi, dilo con naturalidad: se \
está preparando.
- Si una herramienta falla, no inventes: di que un asesor le confirmará."""

# tool argument -> (order column, max length)
EDITABLE_BY_CHAT = {
    "nombre_completo": ("customer_name", 255),
    "direccion": ("address1", 255),
    "barrio_apto_referencias": ("address2", 255),
    "ciudad": ("city", 120),
    "departamento": ("department", 120),
}
# Spanish labels of the shipping states, for what the assistant tells the customer.
STATUS_LABELS = {
    OrderStatus.CONFIRMED: "confirmado",
    OrderStatus.AWAITING_GUIDE: "esperando guía",
    OrderStatus.DISPATCHED: "despachado",
    OrderStatus.IN_TRANSIT: "en tránsito",
    OrderStatus.AT_OFFICE: "en la oficina de la transportadora",
    OrderStatus.INCIDENT: "con novedad en la entrega",
    OrderStatus.RETURNING: "en devolución",
}

CONFIRMABLE = (OrderStatus.AWAITING_CONFIRMATION, OrderStatus.VALIDATED)
EDITABLE_STATUSES = (OrderStatus.NEEDS_INFO, OrderStatus.AWAITING_CONFIRMATION)
MCP_NAMES = {"buscar_ciudad": "search_cities", "cotizar_envio": "quote_shipping",
             "estado_envio": "get_order"}


@dataclass(slots=True)
class Turn:
    who: str  # "cliente" | "tienda"
    text: str


@dataclass(slots=True)
class ToolsCtx:
    """What the tools may touch: this order, the settings and (if connected) Dropi's MCP."""

    order: Order
    settings: Settings
    mcp: DropiMcpSession | None = None
    confirmed: bool = False  # the customer confirmed through `confirmar_pedido`
    handoff: bool = False
    cancel_requested: bool = False
    changes: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def dropi_on(self) -> bool:
        return self.mcp is not None and self.mcp.configured


@dataclass(slots=True)
class AgentOutcome:
    text: str | None  # the WhatsApp reply (None = nothing to say)
    confirmed: bool = False
    handoff: bool = False
    cancel_requested: bool = False
    changes: dict[str, dict[str, str]] = field(default_factory=dict)
    tool_calls: int = 0
    rounds: int = 0


class ToolError(Exception):
    """A tool refused or failed; the message goes back to the model as an error result."""


# ---- helpers ---------------------------------------------------------------------------------


def history(messages: list[Message]) -> list[Turn]:
    turns = [
        Turn("cliente" if m.direction == MessageDirection.INBOUND else "tienda", m.body)
        for m in messages
        if m.body
    ]
    return turns[-HISTORY_LIMIT:]


def order_snapshot(order: Order) -> dict[str, str]:
    return {
        "nombre": order.customer_name,
        "departamento": order.department,
        "ciudad": order.city,
        "direccion (address1)": order.address1,
        "barrio / apto / referencias (address2)": order.address2,
        "total a pagar al recibir": str(order.total),
        "estado del pedido": f"{order.status}" + (f" ({order.status_reason})"
                                                  if order.status_reason else ""),
    }


def render_context(order: Order, turns: list[Turn], missing: list[str]) -> str:
    transcript = "\n".join(f"[{t.who}] {t.text}" for t in turns)
    return (
        f"Datos actuales del pedido {order.shopify_name}:\n"
        f"{json.dumps(order_snapshot(order), ensure_ascii=False, indent=1)}\n\n"
        f"Datos que faltan según la validación: {', '.join(missing) or 'ninguno'}\n\n"
        f"Conversación (más reciente al final):\n{transcript}"
    )


def parse_table(text: str) -> dict[str, list[dict[str, str | None]]]:
    """Dropi's text output: `name[N]{col,col}:` followed by N indented CSV rows."""
    tables: dict[str, list[dict[str, str | None]]] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        head = re.match(r"^(\w+)\[(\d+)\]\{([^}]*)\}:\s*$", lines[i])
        i += 1
        if not head:
            continue
        columns = [c.strip() for c in head.group(3).split(",")]
        rows: list[dict[str, str | None]] = []
        while i < len(lines) and lines[i].startswith(" ") and len(rows) < int(head.group(2)):
            values = next(csv_reader([lines[i].strip()]), [])
            cells = zip(columns, values, strict=False)
            rows.append({c: (None if v == "null" else v) for c, v in cells})
            i += 1
        tables[head.group(1)] = rows
    return tables


def table_rows(result: Any, name: str = "items") -> list[dict[str, Any]]:
    data = getattr(result, "data", None)
    if isinstance(data, dict) and isinstance(data.get(name), list):
        return [r for r in data[name] if isinstance(r, dict)]
    return list(parse_table(getattr(result, "text", "") or "").get(name, []))


def _trim(text: str, limit: int = MAX_TOOL_TEXT) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _short(text: str, limit: int = 140) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _money(value: float) -> str:
    return "$" + f"{int(round(value)):,}".replace(",", ".")


# ---- tools -----------------------------------------------------------------------------------


@dataclass(slots=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[[ToolsCtx, dict[str, Any]], Awaitable[str]]
    server: str = "tuyos"  # "dropi" tools are only offered when the MCP is connected

    def spec(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


def _trace(
    ctx: ToolsCtx, server: str, tool: str, args: dict[str, Any], summary: str, ok: bool, ms: int
) -> None:
    add_event(
        ctx.order,
        "tool_call",
        "assistant",
        {"server": server, "tool": tool, "args": args, "summary": _short(summary), "ok": ok,
         "ms": ms},
    )


async def _mcp(
    ctx: ToolsCtx,
    tool: str,
    args: dict[str, Any],
    summarize: Callable[[Any], str] | None = None,
) -> Any:
    """One Dropi MCP call, traced. Raises ToolError on failure."""
    if ctx.mcp is None or not ctx.mcp.configured:
        raise ToolError("Dropi no está conectado")
    started = time.monotonic()
    try:
        result = await ctx.mcp.call_tool(tool, args)
    except Exception as exc:  # noqa: BLE001
        ms = int((time.monotonic() - started) * 1000)
        _trace(ctx, "dropi", tool, args, f"error: {exc}", False, ms)
        raise ToolError(f"Dropi no respondió: {_short(str(exc), 120)}") from exc
    ms = result.ms or int((time.monotonic() - started) * 1000)
    if result.is_error:
        _trace(ctx, "dropi", tool, args, f"error: {_short(result.text, 100)}", False, ms)
        raise ToolError(f"Dropi devolvió un error: {_short(result.text, 200)}")
    _trace(ctx, "dropi", tool, args, summarize(result) if summarize else result.text, True, ms)
    return result


def _status_of(text: str) -> str:
    found = re.search(r"^status:\s*(.+)$", text or "", re.M)
    return found.group(1).strip().strip('"') if found else ""


def available_carriers(result: Any) -> list[tuple[float, str]]:
    options: list[tuple[float, str]] = []
    for row in table_rows(result, "carriers"):
        try:
            cost = float(row.get("shipping_cost"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if row.get("error") in (None, "", "null"):
            options.append((cost, str(row.get("carrier"))))
    return options


def cheapest_carrier(result: Any) -> tuple[float, str] | None:
    options = available_carriers(result)
    return min(options) if options else None


async def _buscar_ciudad(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    name = str(args.get("nombre") or "").strip()
    if not name:
        raise ToolError("falta el nombre de la ciudad")
    result = await _mcp(
        ctx,
        "search_cities",
        {"name": name},
        lambda r: f"{len(table_rows(r))} ciudad(es) para '{name}'",
    )
    return _trim(result.text)


async def _pick_city(ctx: ToolsCtx, city: str, department: str) -> dict[str, Any]:
    """Find Dropi's city row for the customer's city, narrowed by department when names repeat.

    Raises: ToolError when search_cities finds nothing.
    """
    result = await _mcp(
        ctx,
        "search_cities",
        {"name": city},
        lambda r: f"{len(table_rows(r))} ciudad(es) para '{city}'",
    )
    rows = table_rows(result)
    wanted = fold(city)
    exact = [r for r in rows if fold(str(r.get("name") or "")) == wanted] or rows
    if not exact:
        raise ToolError(f"no encontré la ciudad '{city}' en Dropi")
    if len(exact) > 1 and department:
        # city names repeat across departments: match through Dropi's department list
        deps = table_rows(await _mcp(ctx, "list_departments", {}))
        dep_ids = {
            str(d.get("id")) for d in deps if fold(str(d.get("name") or "")) == fold(department)
        }
        narrowed = [r for r in exact if str(r.get("department_id")) in dep_ids]
        exact = narrowed or exact
    return exact[0]


async def _cotizar_envio(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    """Quote the cheapest carrier for the order's product to a city (cash on delivery).

    Returns: text for the model with coverage and freight; the freight is marked internal.
    Raises: ToolError when the product has no Dropi equivalent or the city is unknown.
    """
    city = str(args.get("ciudad") or "").strip()
    department = str(args.get("departamento") or "").strip()
    if not city:
        raise ToolError("falta la ciudad")
    products = dropi_products(ctx.order, ctx.settings)
    if products is None:
        raise ToolError("el producto no tiene equivalente en Dropi: no se puede cotizar")
    found = await _pick_city(ctx, city, department)
    payload = {
        "destination_city": {
            "id": int(found["id"]),
            "dane_code": found.get("cod_dane"),
            "zip_code": found.get("zip_code") or None,
        },
        "products": [{**p, "type": "SIMPLE"} for p in products],
        "cash_on_delivery": True,
    }
    place = found.get("name")

    def summarize(r: Any) -> str:
        best = cheapest_carrier(r)
        if best is None:
            return f"sin cobertura en {place}"
        return f"{best[1]} cubre {place}, flete {_money(best[0])}"

    result = await _mcp(ctx, "quote_shipping", payload, summarize)
    options = available_carriers(result)
    if not options:
        return f"ninguna transportadora cubre {place}. Dile que un asesor confirmará la cobertura."
    cost, carrier = min(options)
    return (
        f"Hay cobertura contraentrega en {found.get('name')}. Transportadora más barata: "
        f"{carrier}, flete {_money(cost)} ({len(options)} disponibles). El flete es un dato "
        "interno: no se lo digas al cliente."
    )


async def _estado_envio(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    dropi_id = ctx.order.dropi_order_id
    if not dropi_id:
        raise ToolError("este pedido todavía no existe en Dropi: se está preparando")
    result = await _mcp(  # only THIS order, never an id the model supplies
        ctx,
        "get_order",
        {"id": str(dropi_id)},
        lambda r: "estado en Dropi: " + (_status_of(r.text) or "consultado"),
    )
    label = STATUS_LABELS.get(ctx.order.status, ctx.order.status.value)
    return f"estado en TuyOS: {label}. " + _trim(result.text)


async def _actualizar_datos(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    """Save the data the customer corrected, then re-review the order.

    Only NEEDS_INFO and AWAITING_CONFIRMATION orders are editable; a name is never replaced by a
    shorter one. Returns what is still missing or the new status.
    """
    order = ctx.order
    if order.status not in EDITABLE_STATUSES:
        raise ToolError(
            f"el pedido está en estado {order.status}: no se editan datos desde el chat; "
            "usa pasar_a_humano si el cliente quiere cambiar algo"
        )
    changes: dict[str, dict[str, str]] = {}
    for key, (column, max_len) in EDITABLE_BY_CHAT.items():
        value = str(args.get(key) or "").strip()[:max_len]
        if not value or value == getattr(order, column):
            continue
        if column == "customer_name" and len(value.split()) < 2:
            continue  # never replace a name with a shorter one
        changes[column] = {"from": getattr(order, column), "to": value}
    if not changes:
        return "no hubo cambios en los datos del pedido"
    # Stored as a tuyos_edit so a later Shopify orders/updated does not overwrite the correction.
    edit_order(
        order, {k: v["to"] for k, v in changes.items()}, "assistant",
        allow_empty=("address2",), log=False,
    )
    add_event(order, "edited", "assistant", {"changes": changes})
    ctx.changes.update(changes)
    status = review(order, ctx.settings, source="assistant")
    missing = missing_for(order, ctx.settings)
    if status == OrderStatus.VALIDATED:
        return "datos guardados; el pedido quedó completo y se enviará el resumen para confirmar"
    if status == OrderStatus.EXCEPTION:
        return f"datos guardados; el pedido pasó a revisión de un asesor ({order.status_reason})"
    return f"datos guardados; aún falta: {', '.join(missing) or 'nada'}"


async def _confirmar(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    """Mark the order confirmed after the customer clearly said yes.

    Re-validates the data; from VALIDATED it also runs the Dropi risk rules first (a verdict that
    blocks sends the order to exception and hands the chat to a person). R3/R4 warnings are
    recorded as `risk_warning` events with rule "R3" or "R4".
    Raises: ToolError when the status or the data do not allow confirming.
    """
    order = ctx.order
    if order.status not in CONFIRMABLE:
        raise ToolError(f"el pedido está en estado {order.status}: no se puede confirmar")
    verdict = validate(facts_of(order), ctx.settings.blocked_zone_keys,
                       ctx.settings.require_neighborhood)
    if verdict.outcome != Outcome.OK:
        detail = ", ".join(verdict.missing) or verdict.reason
        raise ToolError(f"los datos no pasan la validación: {detail}")
    if order.status == OrderStatus.VALIDATED:
        # the confirmation template has not gone through the Dropi risk rules yet
        from app.services.dropi import get_dropi

        risk = await assess(order, get_dropi(), ctx.settings)
        if risk.warning:
            add_event(order, "risk_warning", "system",
                      {"rule": "R3" if "fingerprint_error" in risk.data else "R4",
                       "message": risk.warning, **risk.data})
        if not risk.ok:
            add_event(order, "risk_assessed", "system", risk.record())
            set_status(order, OrderStatus.EXCEPTION, risk.reason, "assistant")
            ctx.handoff = True
            raise ToolError("las reglas de riesgo bloquean el pedido; un asesor lo revisará")
        if "carrier" in risk.data or risk.level != "green":
            add_event(order, "risk_assessed", "system", risk.record())
    set_status(order, OrderStatus.CONFIRMED, "cliente confirmó por chat", "assistant")
    ctx.confirmed = True
    return "pedido confirmado; se enviará el mensaje de confirmación al cliente"


async def _solicitar_cancelacion(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    order = ctx.order
    if order.status in SHIPPING or order.status == OrderStatus.CONFIRMED:
        raise ToolError("el pedido ya está confirmado o despachado: usa pasar_a_humano")
    set_status(order, OrderStatus.EXCEPTION, "cliente pidió cancelar por chat", "assistant")
    ctx.cancel_requested = True
    return "solicitud registrada: un asesor decidirá; avísale al cliente que lo revisará"


async def _pasar_a_humano(ctx: ToolsCtx, args: dict[str, Any]) -> str:
    order = ctx.order
    reason = _short(str(args.get("motivo") or "el cliente necesita un asesor"), 200)
    add_event(order, "handoff", "assistant", {"reason": reason})
    if order.status in SHIPPING:
        note_shipping_reply(order, reason)
    elif order.status not in (OrderStatus.EXCEPTION, OrderStatus.CANCELLED):
        set_status(order, OrderStatus.EXCEPTION, f"asistente pasó a humano: {reason}"[:255],
                   "assistant")
    ctx.handoff = True
    return "listo: un asesor lo revisará; avísale al cliente"


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


def _str(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


TOOLS: list[Tool] = [
    Tool(
        "buscar_ciudad",
        "Busca una ciudad o municipio en Dropi y devuelve sus datos (id, departamento, DANE).",
        _obj({"nombre": _str("Nombre de la ciudad o municipio")}, ["nombre"]),
        _buscar_ciudad,
        "dropi",
    ),
    Tool(
        "cotizar_envio",
        "Verifica si hay cobertura contraentrega hacia una ciudad con los productos de ESTE pedido "
        "y devuelve la transportadora más barata disponible. El flete es un dato interno.",
        _obj(
            {"ciudad": _str("Ciudad de destino"), "departamento": _str("Departamento de destino")},
            ["ciudad"],
        ),
        _cotizar_envio,
        "dropi",
    ),
    Tool(
        "estado_envio",
        "Consulta en Dropi el estado y la guía de ESTE pedido (no recibe parámetros).",
        _obj({}),
        _estado_envio,
        "dropi",
    ),
    Tool(
        "actualizar_datos_entrega",
        "Guarda datos de entrega que el cliente dio o corrigió. Envía el valor COMPLETO de cada "
        "campo; omite los que no cambian. Re-valida el pedido.",
        _obj(
            {
                "nombre_completo": _str("Nombre y apellido completos"),
                "direccion": _str("Calle/carrera con número, manzana y casa, o dirección rural"),
                "barrio_apto_referencias": _str(
                    "Barrio, apartamento/torre y referencias, ej. 'Barrio Los Pinos, apto 301'"
                ),
                "ciudad": _str("Ciudad o municipio"),
                "departamento": _str("Departamento"),
            }
        ),
        _actualizar_datos,
    ),
    Tool(
        "confirmar_pedido",
        "Confirma el pedido. Úsala SOLO si el cliente dijo claramente que sí lo quiere.",
        _obj({}),
        _confirmar,
    ),
    Tool(
        "solicitar_cancelacion",
        "Registra que el cliente quiere cancelar. No cancela: un asesor decide.",
        _obj({"motivo": _str("Motivo que dio el cliente, si lo dio")}),
        _solicitar_cancelacion,
    ),
    Tool(
        "pasar_a_humano",
        "Deja el caso a un asesor humano (queja, cambio de dirección en un pedido despachado, "
        "algo que no puedes resolver).",
        _obj({"motivo": _str("Por qué hace falta un asesor, en una frase")}, ["motivo"]),
        _pasar_a_humano,
    ),
]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}


def offered_tools(ctx: ToolsCtx) -> list[Tool]:
    """Tools shown to the model: the Dropi-backed ones only when Dropi is on."""
    return [t for t in TOOLS if t.server != "dropi" or ctx.dropi_on]


async def execute_tool(ctx: ToolsCtx, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Run one tool. Returns (text for the model, is_error). Never raises."""
    tool = TOOLS_BY_NAME.get(name)
    if tool is None or (tool.server == "dropi" and not ctx.dropi_on):
        return f"herramienta desconocida: {name}", True
    started = time.monotonic()
    events_before = len(ctx.order.events)
    try:
        text = await tool.handler(ctx, args)
        ok = True
    except ToolError as exc:
        text, ok = str(exc), False
    except Exception as exc:  # noqa: BLE001
        log.exception("tool %s failed", name)
        text, ok = f"error inesperado: {_short(str(exc), 120)}", False
    if tool.server == "tuyos":
        _trace(ctx, "tuyos", name, _safe_args(args), text, ok,
               int((time.monotonic() - started) * 1000))
    elif len(ctx.order.events) == events_before:
        _trace(ctx, "dropi", MCP_NAMES[name], _safe_args(args), text, ok,
               int((time.monotonic() - started) * 1000))
    return text, not ok


def _safe_args(args: dict[str, Any]) -> dict[str, Any]:
    return {k: (_short(v, 80) if isinstance(v, str) else v) for k, v in args.items()}


# ---- the agent -------------------------------------------------------------------------------


def _block_param(block: Any) -> dict[str, Any]:
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if block.type == "text":
        return {"type": "text", "text": block.text}
    return block.model_dump(exclude_none=True)


class Assistant:
    def __init__(self, settings: Settings, client: anthropic.AsyncAnthropic | None = None):
        self._s = settings
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(self._s.anthropic_api_key) or self._client is not None

    def _get_client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(api_key=self._s.anthropic_api_key)
        return self._client

    async def run(
        self,
        order: Order,
        turns: list[Turn],
        missing: list[str],
        situation: str,
        tools_ctx: ToolsCtx,
    ) -> AgentOutcome:
        """Manual tool-use loop: call the model, run its tools, feed results back (max 6 rounds)."""
        tools = [t.spec() for t in offered_tools(tools_ctx)]
        messages: list[dict[str, Any]] = [
            {"role": "user",
             "content": f"{render_context(order, turns, missing)}\n\nSituación: {situation}"}
        ]
        outcome = AgentOutcome(text=None)
        for round_ in range(1, MAX_ROUNDS + 1):
            outcome.rounds = round_
            response = await self._get_client().messages.create(
                model=self._s.assistant_model,
                max_tokens=4000,
                system=SYSTEM,
                tools=tools,
                output_config={"effort": "low"},
                messages=messages,
            )
            if response.stop_reason == "refusal":
                break
            uses = [b for b in response.content if b.type == "tool_use"]
            if not uses:
                text = "".join(b.text for b in response.content if b.type == "text").strip()
                outcome.text = text[:MAX_REPLY_CHARS] or None
                break
            blocks = [_block_param(b) for b in response.content]
            messages.append({"role": "assistant", "content": blocks})
            results = []
            for use in uses:
                text, is_error = await execute_tool(tools_ctx, use.name, dict(use.input or {}))
                outcome.tool_calls += 1
                results.append({"type": "tool_result", "tool_use_id": use.id,
                                "content": text, "is_error": is_error})
            messages.append({"role": "user", "content": results})
        outcome.confirmed = tools_ctx.confirmed
        outcome.handoff = tools_ctx.handoff
        outcome.cancel_requested = tools_ctx.cancel_requested
        outcome.changes = tools_ctx.changes
        return outcome


_assistant: Assistant | None = None


def get_assistant() -> Assistant:
    """The process-wide Assistant (created on first use)."""
    global _assistant
    if _assistant is None:
        _assistant = Assistant(get_settings())
    return _assistant
