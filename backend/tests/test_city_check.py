"""Destination city validated against Dropi (search_cities, via the quote) before confirming."""

from sqlalchemy import select

from app import worker
from app.models import Order, OrderStatus
from app.services.dropi import CarrierQuote, QuoteList
from app.services.dropi_errors import DropiUnavailable
from app.services.review import review
from app.services.risk import assess
from tests.test_risk_dispatch import FakeDropi, load, patch_worker, settings
from tests.test_whatsapp import at, make_order


class UnknownCityDropi(FakeDropi):
    async def quote_shipping(self, city, department, products):
        unknown = QuoteList()
        unknown.city_found = False
        return unknown


class RespellingDropi(FakeDropi):
    async def quote_shipping(self, city, department, products):
        quotes = QuoteList([CarrierQuote("ENVIA", 16257, 7)])
        quotes.dropi_city = "BOGOTA"
        return quotes


class FakeRedis:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, *args, **kw):
        self.jobs.append((name, args, kw.get("_job_id")))


async def test_unknown_city_is_a_yellow_note_in_assess(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, UnknownCityDropi(), settings())
    assert not verdict.ok and verdict.level == "yellow"
    assert verdict.reason == (
        "Dropi no reconoce la ciudad 'Medellín' en Antioquia: pide el municipio")
    assert verdict.data["city_unrecognized"] is True


async def test_unknown_city_asks_the_customer_instead_of_confirming(session_factory, monkeypatch):
    patch_worker(monkeypatch, session_factory, UnknownCityDropi())
    monkeypatch.setattr(worker, "datetime", at(15))
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    redis = FakeRedis()
    assert await worker.send_confirmation({"redis": redis}, order_id) == "needs_city"
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.NEEDS_INFO
    assert [e.data["fields"] for e in order.events if e.type == "missing_data"] == [["ciudad"]]
    assert redis.jobs[0][0] == "send_missing_info"
    # An hourly revalidation keeps waiting; a corrected city releases the order.
    assert review(order, settings()) == OrderStatus.NEEDS_INFO
    order.city = "Envigado"
    assert review(order, settings()) == OrderStatus.VALIDATED


async def test_city_with_other_spelling_is_not_blocked(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    order.city = "Bogota D.C."
    verdict = await assess(order, RespellingDropi(), settings())
    assert verdict.ok and "city_unrecognized" not in verdict.data
    assert verdict.data["dropi_city"] == "BOGOTA"


async def test_dropi_down_is_a_warning_not_a_city_problem(session_factory, monkeypatch):
    dropi = FakeDropi(quote_error=DropiUnavailable("caído"))
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, dropi, settings())
    assert verdict.ok and verdict.warning.startswith("R4 sin verificar")
    assert "city_unrecognized" not in verdict.data


async def test_known_city_confirms_normally(session_factory, monkeypatch):
    patch_worker(monkeypatch, session_factory, FakeDropi())
    monkeypatch.setattr(worker, "datetime", at(15))
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    assert await worker.send_confirmation({"redis": FakeRedis()}, order_id) == "sent"
    async with session_factory() as s:
        assert (await s.execute(select(Order))).scalar_one().status == (
            OrderStatus.AWAITING_CONFIRMATION)


def test_city_candidates_clean_what_customers_type():
    from app.services.dropi_mcp import _city_candidates
    assert _city_candidates("Cali Valle", "Valle del Cauca") == ["Cali Valle", "Cali"]
    bogota = ["Bogotá D.C.", "Bogota D.C.", "Bogota"]
    assert _city_candidates("Bogotá D.C.", "Bogotá, D.C.") == bogota
    assert _city_candidates("Medellín, Antioquia", "Antioquia")[-1] == "Medellin"
    assert _city_candidates("Santa Marta", "Magdalena") == ["Santa Marta"]  # never "Santa"
    assert _city_candidates("CIRCASIA", "Quindío") == ["CIRCASIA"]


async def test_create_order_sends_dropis_city_for_a_typed_city(monkeypatch):
    """"Cali Valle" must reach Dropi as CALI, not as the raw text (create_order resolves too)."""
    from app.services import dropi_mcp
    from app.services.dropi import DropiOrderRequest
    calls = []

    async def fake_resolve(self, city, department, result=None):
        calls.append(city)
        return {"name": "CALI", "department_id": 12} if city == "Cali" else None

    async def fake_dept(self, department_id):
        return "VALLE"

    async def fake_call(self, name, args):
        calls.append(args)
        return dropi_mcp.McpToolResult(tool=name, text="", data={"order_id": 1})

    monkeypatch.setattr(dropi_mcp.McpDropi, "_resolve_city", fake_resolve)
    monkeypatch.setattr(dropi_mcp.McpDropi, "_department_name", fake_dept)
    monkeypatch.setattr(dropi_mcp.McpDropi, "_call", fake_call)
    api = dropi_mcp.McpDropi(session=object())
    request = DropiOrderRequest(name="Ana", surname="Pérez", phone="3001112233",
                                address="Calle 1", department="Valle del Cauca", city="Cali Valle",
                                products=[{"id": 1, "price": 1000, "quantity": 1}],
                                shop_order_id="1", shop_order_number="#1")
    await api.create_order(request)
    sent = calls[-1]
    assert calls[:2] == ["Cali Valle", "Cali"]
    assert (sent["city"], sent["state"]) == ("CALI", "VALLE")
