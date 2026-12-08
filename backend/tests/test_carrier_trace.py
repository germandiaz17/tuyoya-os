"""The carrier choice at dispatch leaves a `tool_call` event; repeats do not pile up."""

from app.services.dropi import CarrierQuote
from app.services.dropi_errors import DropiUnavailable
from app.services.risk import assess, choose_carrier
from tests.test_risk_dispatch import FakeDropi, load, settings
from tests.test_whatsapp import make_order


def traces(order):
    return [e for e in order.events if e.type == "tool_call" and e.data["tool"] == "quote_shipping"]


async def test_dispatch_quote_success_is_traced(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    quote, _ = await choose_carrier(order, FakeDropi([CarrierQuote("ENVIA", 16257, 7)]),
                                    settings())
    assert quote.carrier == "ENVIA"
    [event] = traces(order)
    assert event.source == "dispatch" and event.data["ok"] is True
    assert event.data["summary"] == "ENVIA $16.257 (más barata)"
    assert event.data["args"]["city"] == "Medellín"


async def test_dispatch_quote_error_is_traced_and_still_raises(session_factory):
    import pytest

    order = await load(session_factory, await make_order(session_factory))
    with pytest.raises(DropiUnavailable):
        await choose_carrier(order, FakeDropi(quote_error=DropiUnavailable("caído")), settings())
    [event] = traces(order)
    assert event.source == "dispatch" and event.data["ok"] is False and event.data["error"]


async def test_repeated_identical_traces_are_skipped(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi()
    for _ in range(3):
        await assess(order, dropi, settings())
    assert len(traces(order)) == 1
    dropi.quotes = [CarrierQuote("ENVIA", 15000, 7), CarrierQuote("TCC", 14000, 5)]
    await assess(order, dropi, settings())  # a different result is recorded
    assert len(traces(order)) == 2
