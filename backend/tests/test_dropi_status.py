from pathlib import Path

import pytest

from app.models import OrderStatus
from app.services.dropi import map_status
from app.services.dropi_status import (
    CONFIRM_IN_DROPI,
    INFORMATIONAL,
    OUT_FOR_DELIVERY,
    classify,
    normalize,
)

FIXTURE = Path(__file__).parent / "fixtures" / "dropi_statuses.txt"
LINES = [line for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_fixture_is_loaded():
    assert len(LINES) > 150


@pytest.mark.parametrize("line", LINES)
def test_every_dropi_status_is_classified_or_informational(line):
    raw = normalize(line)
    assert classify(line) is not None or raw in INFORMATIONAL, f"unmapped Dropi status: {line!r}"


def test_normalize():
    assert normalize("  En_distribución   urbana ") == "EN DISTRIBUCION URBANA"
    assert normalize("GUIA_GENERADA") == "GUIA GENERADA"
    assert normalize("Novedad en aeropuerto  ") == "NOVEDAD EN AEROPUERTO"
    assert normalize(None) == ""


def test_accents_and_underscores_classify_the_same():
    assert classify("ENVÍO ADMITIDO") == classify("ENVIO ADMITIDO") == OrderStatus.DISPATCHED
    assert classify("en_reparto") == classify("En Reparto") == OrderStatus.IN_TRANSIT
    assert classify("Reclame en oficina") == OrderStatus.AT_OFFICE


def test_broken_encoding_variants():
    assert classify("ENVO ADMITIDO") == OrderStatus.DISPATCHED
    assert classify("DISTRIBUCIN") == OrderStatus.IN_TRANSIT
    assert classify("EN DISTRIBUCIN URBANA") == OrderStatus.IN_TRANSIT
    assert classify("EN PROCESO DE DEVOLUCIN") == OrderStatus.RETURNING
    assert classify("DEVOLUCIN RATIFICADA") == OrderStatus.RETURNING
    assert classify("EN CONFIRMACIN TELEFNICA") == OrderStatus.IN_TRANSIT
    assert classify("NO LLEGO EL ENVO FSICO") == OrderStatus.EXCEPTION
    assert classify("DISPOSICIN FINAL") == OrderStatus.EXCEPTION
    assert classify("NOTA CRDITO") is None and normalize("NOTA CRDITO") in INFORMATIONAL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("PENDIENTE CONFIRMACION", OrderStatus.CONFIRMED),
        ("PENDIENTE", OrderStatus.AWAITING_GUIDE),
        ("GENERANDO GUIA", OrderStatus.AWAITING_GUIDE),
        ("GUIA GENERADA", OrderStatus.DISPATCHED),
        ("EN TRANSITO", OrderStatus.IN_TRANSIT),
        ("PARA RECLAMAR EN OFICINA", OrderStatus.AT_OFFICE),
        ("INTENTO DE ENTREGA", OrderStatus.INCIDENT),
        ("ENTREGADA", OrderStatus.DELIVERED),
        ("DEVOLUCION EN TRANSITO", OrderStatus.RETURNING),
        ("DEVOLUCION", OrderStatus.RETURNED),
        ("CANCELADO", OrderStatus.CANCELLED),
        ("GUIA ANULADA", OrderStatus.EXCEPTION),
        ("ENTREGADA PARCIALMENTE", OrderStatus.EXCEPTION),
    ],
)
def test_table_samples(text, expected):
    assert classify(text) == expected


def test_unknown_and_informational_are_none():
    assert classify("ALGO NUEVO DE DROPI") is None
    assert classify("") is None
    assert classify("FACTURADO") is None


def test_out_for_delivery_is_in_transit():
    for raw in OUT_FOR_DELIVERY:
        assert classify(raw) == OrderStatus.IN_TRANSIT


def test_map_status_is_the_same_classifier_and_constant_reexported():
    assert map_status is classify
    from app.services.conversations import CONFIRM_IN_DROPI as reexported

    assert reexported == CONFIRM_IN_DROPI == "Confirmar en Dropi"
