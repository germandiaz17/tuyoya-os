"""QA fixes: WhatsApp send failures (A2), poison orders (M2), variable products (M3), B8."""


import pytest
from arq import Retry

from app import worker
from app.models import Order, OrderStatus
from app.services import health
from app.services.dispatch import build_request
from app.services.risk import CarrierQuote, assess, choose_carrier, variation_problem
from app.services.whatsapp import WhatsAppError
from tests.test_dispatch_mcp import LookupDropi
from tests.test_health import add_event, add_order, make_settings
from tests.test_risk_dispatch import FakeDropi, load, patch_worker, settings
from tests.test_stock import add_snaps, assessed, by_key
from tests.test_whatsapp import at, make_order, wa_settings


class FailingWA:
    configured = True

    def __init__(self, message):
        self.message = message

    async def send_template(self, *a, **k):
        raise WhatsAppError(self.message)

    send_text = send_template


@pytest.fixture
def alerts(monkeypatch):
    raised = []

    async def fake(key, message, **kw):
        raised.append(key)
        return True

    monkeypatch.setattr(worker, "raise_alert", fake)
    return raised


def wire(monkeypatch, session_factory, message, try_at=15):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: wa_settings())
    monkeypatch.setattr(worker, "get_dropi", lambda: FakeDropi([CarrierQuote("ENVIA", 15000, 1)]))
    monkeypatch.setattr(worker, "get_whatsapp", lambda: FailingWA(message))
    monkeypatch.setattr(worker, "datetime", at(try_at))


async def test_transient_whatsapp_failure_is_retried_with_backoff(
    session_factory, monkeypatch, alerts
):
    wire(monkeypatch, session_factory, "send failed: HTTP 503 unavailable")
    oid = await make_order(session_factory, status=OrderStatus.VALIDATED)
    with pytest.raises(Retry) as info:
        await worker.send_confirmation({"job_try": 1}, oid)
    assert info.value.defer_score == 60 * 1000
    with pytest.raises(Retry) as info:
        await worker.send_confirmation({"job_try": 2}, oid)
    assert info.value.defer_score == 300 * 1000
    assert "whatsapp_send_failed" in [e.type for e in (await load(session_factory, oid)).events]
    assert alerts == []


async def test_whatsapp_retries_are_bounded(session_factory, monkeypatch, alerts):
    wire(monkeypatch, session_factory, "send failed: HTTP 500")
    oid = await make_order(session_factory, status=OrderStatus.VALIDATED)
    with pytest.raises(WhatsAppError):
        await worker.send_confirmation({"job_try": worker.WA_MAX_TRIES}, oid)


@pytest.mark.parametrize("message", [
    "send failed: HTTP 401 Invalid OAuth access token",
    "send failed: HTTP 400 (#190) Access token expired",
])
async def test_whatsapp_auth_error_alerts_and_does_not_retry(
    session_factory, monkeypatch, alerts, message
):
    wire(monkeypatch, session_factory, message)
    oid = await make_order(session_factory, status=OrderStatus.VALIDATED)
    with pytest.raises(WhatsAppError):
        await worker.send_confirmation({"job_try": 1}, oid)
    assert alerts == ["whatsapp"]


async def test_permanent_client_error_is_not_retried(session_factory, monkeypatch, alerts):
    wire(monkeypatch, session_factory, "send failed: HTTP 400 template not found")
    oid = await make_order(session_factory, status=OrderStatus.VALIDATED)
    with pytest.raises(WhatsAppError):
        await worker.send_confirmation({"job_try": 1}, oid)
    assert alerts == []


async def test_send_ack_failure_is_retried(session_factory, monkeypatch, alerts):
    wire(monkeypatch, session_factory, "send failed: HTTP 429 rate limit")
    oid = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    with pytest.raises(Retry):
        await worker.send_ack({"job_try": 1}, oid, "confirm")


async def test_health_counts_whatsapp_send_failed_events(session_factory):
    oid = await add_order(session_factory)
    cfg = make_settings()
    async with session_factory() as s:
        item = next(i for i in await health.check_integrations(s, cfg) if i["key"] == "whatsapp")
    assert item["status"] == "ok"
    await add_event(session_factory, oid, "whatsapp_send_failed", {"error": "HTTP 401"})
    async with session_factory() as s:
        item = next(i for i in await health.check_integrations(s, cfg) if i["key"] == "whatsapp")
    assert item["status"] == "warn"
    await add_event(session_factory, oid, "whatsapp_send_failed", {"error": "HTTP 401"})
    async with session_factory() as s:
        item = next(i for i in await health.check_integrations(s, cfg) if i["key"] == "whatsapp")
    assert item["status"] == "down"


async def test_poison_order_does_not_block_the_rest_of_dispatch(session_factory, monkeypatch):
    dropi = LookupDropi([])
    patch_worker(monkeypatch, session_factory, dropi)
    bad = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=1)
    good = await make_order(session_factory, status=OrderStatus.CONFIRMED, shopify_id=2,
                            phone="+573001112299")
    async with session_factory() as s:
        (await s.get(Order, bad)).raw = {
            "line_items": [{"title": "Crema Candela", "price": "abc", "quantity": 1}]}
        (await s.get(Order, good)).raw = {
            "line_items": [{"title": "Crema Candela 300 ml", "price": "89900", "quantity": 1}]}
        await s.commit()
    assert await worker.dispatch_confirmed({}) == 1
    broken = await load(session_factory, bad)
    assert broken.status == OrderStatus.EXCEPTION and "error interno" in broken.status_reason
    assert (await load(session_factory, good)).dropi_order_id
    assert len(dropi.created) == 1


def polo_order(sku, status=OrderStatus.CONFIRMED):
    return Order(
        shopify_id=9, shopify_name="#9", customer_name="Ana Pérez", status=status,
        address1="Calle 1", total=89900,
        raw={"line_items": [{"title": "Polo Piqué", "sku": sku, "price": "89900", "quantity": 1}]},
    )


@pytest.mark.parametrize("sku", ["", "POLO-M", None, "2293984"])
def test_variable_product_without_numeric_variation_is_reported(sku):
    reason = variation_problem(polo_order(sku), settings())
    assert "talla/color" in reason and "Polo" in reason
    request = build_request(polo_order(sku), settings())
    assert isinstance(request, str) and "talla/color" in request


def test_variable_product_with_variation_and_simple_product_pass():
    assert variation_problem(polo_order("5001202"), settings()) == ""
    assert not isinstance(build_request(polo_order("5001202"), settings()), str)
    candela = Order(raw={"line_items": [{"title": "Crema Candela 300 ml", "sku": ""}]})
    assert variation_problem(candela, settings()) == ""


async def test_variable_without_variation_is_not_quoted(session_factory):
    dropi = FakeDropi([CarrierQuote("ENVIA", 15000, 1)])
    verdict = await assess(polo_order(""), dropi, settings())
    assert not verdict.ok and "talla/color" in verdict.reason
    quote, reason = await choose_carrier(polo_order(""), dropi, settings())
    assert quote is None and "talla/color" in reason


async def test_variable_without_variation_goes_to_exception_at_dispatch(
    session_factory, monkeypatch
):
    dropi = LookupDropi([])
    patch_worker(monkeypatch, session_factory, dropi)
    oid = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        (await s.get(Order, oid)).raw = {"line_items": [
            {"title": "Polo Piqué", "sku": "", "price": "89900", "quantity": 1}]}
        await s.commit()
    await worker.dispatch_confirmed({})
    order = await load(session_factory, oid)
    assert order.status == OrderStatus.EXCEPTION and "talla/color" in order.status_reason
    assert dropi.created == []


async def test_product_dropi_stopped_listing_is_unknown(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(0.02, 900), (1, 900)])
    await add_snaps(session_factory, 2293984, "polo", [(0.5, 400), (1, 400)])  # last read 12 h ago
    report = by_key(await assessed(session_factory))
    assert report["candela"]["level"] == "ok"
    assert report["polo"]["level"] == "unknown"
    assert "Dropi no lo list" in report["polo"]["action"]


async def test_recently_read_product_is_not_stale(session_factory):
    await add_snaps(session_factory, 2106565, "candela", [(0.02, 900)])
    await add_snaps(session_factory, 2293984, "polo", [(0.15, 400)])  # 3.6 h: one missed cycle
    assert by_key(await assessed(session_factory))["polo"]["level"] != "unknown"
