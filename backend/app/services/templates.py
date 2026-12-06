"""WhatsApp message templates: one catalog that serves every product.

Each template's body is the text approved by Meta. Its variables are always order data
(customer, products, total, address...), never a product name written into the text, so the
same template works for the whole catalog. The worker sends the template the .env names for
each kind, and the panel stores the same body filled in, so the conversation view shows exactly
what the customer received.

To add a template: append it to TEMPLATES, run `python -m app.cli wa-templates --crear` (it
submits only the ones Meta does not have yet) and, once approved, point the .env at it.
"""

import re
from dataclasses import dataclass

from app.models import Order
from app.services.conversations import format_cop, join_fields, product_summary

# Kinds: what the worker uses each template for (one .env setting per kind).
CONFIRMATION = "confirmation"
REMINDER = "reminder"
MISSING_INFO = "missing_info"
OFFICE = "office"
NOVELTY = "novelty"
ADDRESS_ISSUE = "address_issue"
SHIPPED = "shipped"
OUT_FOR_DELIVERY = "out_for_delivery"
FOLLOW_UP = "follow_up"

# Templates the owner can send by hand from the panel, in the order the panel lists them.
OWNER_NOTICES = (
    "novedad_entrega",
    "direccion_no_encontrada",
    "pedido_despachado",
    "sale_a_reparto",
    "retomar_conversacion",
    "pedido_en_oficina",
)

CONFIRM_BUTTONS = ("Sí, confirmo", "Cancelar")
BRAND = "Te escribimos de Tuyo Ya."
_VARIABLE = re.compile(r"\{\{(\d+)\}\}")


@dataclass(frozen=True, slots=True)
class Template:
    name: str
    kind: str
    body: str
    # Order value that fills each variable, in order: {{1}} = fields[0], {{2}} = fields[1]...
    fields: tuple[str, ...]
    sample: tuple[str, ...]
    buttons: tuple[str, ...] = ()

    def params(
        self, order: Order, missing: list[str] | None = None, extra: dict[str, str] | None = None
    ) -> list[str]:
        values = order_values(order, missing or [])
        values.update(extra or {})
        return [values[f] for f in self.fields]

    def render(self, params: list[str]) -> str:
        return _VARIABLE.sub(lambda m: params[int(m.group(1)) - 1], self.body)


def first_name(order: Order) -> str:
    return (order.customer_name.split() or ["Hola"])[0]


def order_values(order: Order, missing: list[str]) -> dict[str, str]:
    address = order.address1 + (f", {order.address2}" if order.address2 else "")
    return {
        "first_name": first_name(order),
        "products": product_summary(order),
        "total": format_cop(order.total),
        "address": address,
        "place": ", ".join(p for p in (order.city, order.department) if p),
        "city": order.city.title(),
        "missing": join_fields(missing),
        "carrier": (order.carrier or "la transportadora").title(),
        "tracking": order.tracking_code or "",
    }


_CONFIRM_FIELDS = ("first_name", "products", "total", "address", "place")
_CONFIRM_SAMPLE = (
    "Ana", "2 x Creatina en gomitas", "$129.900", "Cra 5 #10-20", "Fusagasugá, Cundinamarca"
)
_OFFICE_FIELDS = ("first_name", "carrier", "city", "tracking", "total")
_OFFICE_SAMPLE = ("Ana", "Servientrega", "Fusagasugá", "123456789", "$129.900")

TEMPLATES: tuple[Template, ...] = (
    # ---- v1: approved at launch, no brand introduction -------------------------------------
    Template(
        "confirmacion_pedido",
        CONFIRMATION,
        "¿Confirmas tu pedido, {{1}}? 👇\n\n🛍️ {{2}}\n💵 Total a pagar al recibir: {{3}}\n"
        "📍 {{4}}, {{5}}\n\nSi los datos están correctos, toca Sí, confirmo para despacharlo.",
        _CONFIRM_FIELDS,
        _CONFIRM_SAMPLE,
        CONFIRM_BUTTONS,
    ),
    Template(
        "recordatorio_confirmacion",
        REMINDER,
        "Hola {{1}}, te recordamos que tu pedido de {{2}} sigue pendiente de confirmación. "
        'Si quieres que lo despachemos, toca el botón "Sí, confirmo".',
        ("first_name", "products"),
        ("Ana", "2 x Creatina en gomitas"),
        CONFIRM_BUTTONS,
    ),
    Template(
        "datos_faltantes",
        MISSING_INFO,
        "Hola {{1}}, para despachar tu pedido nos faltan estos datos: {{2}}. "
        "Respóndenos por aquí con esa información y lo dejamos listo.",
        ("first_name", "missing"),
        ("Ana", "dirección completa y barrio"),
    ),
    Template(
        "recogida_oficina",
        OFFICE,
        "Hola {{1}}, tu pedido llegó a la oficina de {{2}} en {{3}}. Guía {{4}}. "
        "Recógelo con tu cédula y lleva {{5}}. Si no lo recoges pronto, la transportadora "
        "lo devuelve.",
        _OFFICE_FIELDS,
        _OFFICE_SAMPLE,
    ),
    # ---- v2: introduce Tuyo Ya (submitted 2026-11-09) --------------------------------------
    Template(
        "confirmacion_pedido_v2",
        CONFIRMATION,
        "Hola {{1}} 👋 " + BRAND + " Recibimos tu pedido y queremos despacharlo.\n\n"
        "🛍️ {{2}}\n💵 Total a pagar al recibir: {{3}}\n📍 {{4}}, {{5}}\n\n"
        "Si los datos están correctos, toca Sí, confirmo para despacharlo.",
        _CONFIRM_FIELDS,
        _CONFIRM_SAMPLE,
        CONFIRM_BUTTONS,
    ),
    Template(
        "recordatorio_confirmacion_v2",
        REMINDER,
        "Hola {{1}}, " + BRAND + " Tu pedido de {{2}} sigue sin confirmar. "
        "Toca Sí, confirmo para despacharlo, o Cancelar si ya no lo quieres.",
        ("first_name", "products"),
        ("Ana", "2 x Creatina en gomitas"),
        CONFIRM_BUTTONS,
    ),
    Template(
        "recogida_oficina_v2",
        OFFICE,
        "Hola {{1}}, " + BRAND + " Tu pedido llegó a la oficina de {{2}} en {{3}}. "
        "Guía: {{4}}. Recógelo con tu cédula y lleva {{5}} para pagar. "
        "Si no lo recoges pronto, la transportadora lo devuelve.",
        _OFFICE_FIELDS,
        _OFFICE_SAMPLE,
    ),
    # datos_faltantes_v2 is retired on purpose: its text names one product ("Crema Candela").
    # ---- v3: missing data with the products as a variable ----------------------------------
    Template(
        "datos_faltantes_v3",
        MISSING_INFO,
        "Hola {{1}} 👋 " + BRAND + " Recibimos tu pedido de {{2}} y queremos despacharlo, "
        "pero nos falta: {{3}}.\n\n"
        "Respóndenos por este chat con ese dato y lo enviamos de inmediato.",
        ("first_name", "products", "missing"),
        ("Ana", "2 x Creatina en gomitas", "dirección completa y barrio"),
    ),
    # ---- v4: owner notices from the panel (work outside the 24h window) ------------------
    Template(
        "novedad_entrega",
        NOVELTY,
        "Hola {{1}}, " + BRAND + " Tu pedido de {{2}} tuvo una novedad en la entrega: {{3}}. "
        "La transportadora lo va a ofrecer de nuevo. Por favor mantén el celular disponible "
        "y que alguien pueda recibirlo. Responde este mensaje para confirmarnos.",
        ("first_name", "products", "reason"),
        ("Ana", "2 x Creatina en gomitas", "no encontraron a nadie en la dirección"),
    ),
    Template(
        "direccion_no_encontrada",
        ADDRESS_ISSUE,
        "Hola {{1}}, " + BRAND + " La transportadora no pudo ubicar la dirección de tu pedido "
        "de {{2}}: {{3}}. Respóndenos por este chat con la dirección completa, el barrio y "
        "una referencia (color de la casa, local o conjunto) para volver a enviarlo.",
        ("first_name", "products", "address"),
        ("Ana", "2 x Creatina en gomitas", "Cra 5 #10-20"),
    ),
    Template(
        "pedido_despachado",
        SHIPPED,
        "Hola {{1}}, " + BRAND + " Tu pedido de {{2}} ya va en camino con {{3}}. "
        "Número de guía: {{4}}. Ten listos {{5}} para pagar en efectivo cuando te lo entreguen.",
        ("first_name", "products", "carrier", "tracking", "total"),
        ("Ana", "2 x Creatina en gomitas", "Servientrega", "123456789", "$129.900"),
    ),
    Template(
        "sale_a_reparto",
        OUT_FOR_DELIVERY,
        "Hola {{1}}, " + BRAND + " Hoy sale a entrega tu pedido de {{2}}. Por favor mantén "
        "el celular disponible y ten listos {{3}} en efectivo. Si hoy no hay nadie para "
        "recibir, respóndenos por aquí.",
        ("first_name", "products", "total"),
        ("Ana", "2 x Creatina en gomitas", "$129.900"),
    ),
    Template(
        "retomar_conversacion",
        FOLLOW_UP,
        "Hola {{1}}, " + BRAND + " Tenemos una actualización sobre tu pedido de {{2}}. "
        "Respóndenos este mensaje para darte los detalles.",
        ("first_name", "products"),
        ("Ana", "2 x Creatina en gomitas"),
    ),
    Template(
        "pedido_en_oficina",
        OFFICE,
        "Hola {{1}}, " + BRAND + " Buenas noticias: tu pedido ya está en la oficina de {{2}} "
        "en {{3}}, listo para que lo recojas. Número de guía: {{4}}. Presenta tu cédula y "
        "ten listos {{5}} para pagar en efectivo al recibir. Si no lo recoges pronto, la "
        "transportadora lo devuelve. Si tienes alguna duda, respóndenos por este chat.",
        _OFFICE_FIELDS,
        _OFFICE_SAMPLE,
    ),
)

_BY_NAME = {t.name: t for t in TEMPLATES}


def get_template(name: str, kind: str) -> Template:
    """The template the .env names for this kind. Fails loudly on a typo or a retired name."""
    template = _BY_NAME.get(name)
    if template is None:
        raise ValueError(
            f"plantilla de WhatsApp desconocida: {name!r} (ver app/services/templates.py)"
        )
    if template.kind != kind:
        raise ValueError(f"la plantilla {name!r} es de tipo {template.kind}, no {kind}")
    return template
