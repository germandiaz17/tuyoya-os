"""The WhatsApp template catalog serves every product: no product names in the texts."""

import re
from decimal import Decimal

import pytest

from app.models import Order
from app.services.templates import (
    CONFIRMATION,
    MISSING_INFO,
    OFFICE,
    REMINDER,
    TEMPLATES,
    get_template,
)

PRODUCT_NAMES = ("candela", "creatina", "magnesio", "crema", "aspiradora", "cuchillo")


def order(**kw) -> Order:
    data = dict(
        customer_name="Ana Pérez", address1="Calle 10 # 20-30", address2="Barrio Centro",
        city="FUSAGASUGA", department="Cundinamarca", quantity=2, total=Decimal("129900"),
        carrier="envia", tracking_code="T123",
        raw={"line_items": [{"quantity": 2, "title": "Creatina en gomitas – 60 gomas"}]},
    )
    data.update(kw)
    return Order(**data)


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.name)
def test_bodies_are_generic_and_consistent(template):
    body = template.body.lower()
    assert not any(name in body for name in PRODUCT_NAMES), template.name
    numbers = sorted({int(n) for n in re.findall(r"\{\{(\d+)\}\}", template.body)})
    assert numbers == list(range(1, len(template.fields) + 1))  # {{1}}..{{n}}, no gaps
    assert len(template.sample) == len(template.fields)
    assert not template.body.rstrip().endswith("}}")  # Meta rejects a trailing variable


def test_names_are_unique():
    names = [t.name for t in TEMPLATES]
    assert len(names) == len(set(names))


def test_confirmation_v2_fills_order_data():
    t = get_template("confirmacion_pedido_v2", CONFIRMATION)
    text = t.render(t.params(order()))
    assert text.startswith("Hola Ana 👋 Te escribimos de Tuyo Ya.")
    assert "2 x Creatina en gomitas" in text and "$129.900" in text
    assert "Calle 10 # 20-30, Barrio Centro, FUSAGASUGA, Cundinamarca" in text
    assert t.buttons == ("Sí, confirmo", "Cancelar")


def test_missing_info_v3_names_the_products():
    t = get_template("datos_faltantes_v3", MISSING_INFO)
    params = t.params(order(), ["dirección completa", "barrio"])
    assert params == ["Ana", "2 x Creatina en gomitas", "dirección completa y barrio"]


def test_missing_info_v1_keeps_its_two_variables():
    t = get_template("datos_faltantes", MISSING_INFO)
    assert t.params(order(), ["barrio"]) == ["Ana", "barrio"]


def test_reminder_and_office():
    reminder = get_template("recordatorio_confirmacion_v2", REMINDER)
    assert reminder.params(order()) == ["Ana", "2 x Creatina en gomitas"]
    office = get_template("recogida_oficina_v2", OFFICE)
    assert office.params(order()) == ["Ana", "Envia", "Fusagasuga", "T123", "$129.900"]


def test_retired_or_wrong_kind_fails_loudly():
    with pytest.raises(ValueError, match="desconocida"):
        get_template("datos_faltantes_v2", MISSING_INFO)  # named one product: retired
    with pytest.raises(ValueError, match="tipo"):
        get_template("recogida_oficina", CONFIRMATION)
