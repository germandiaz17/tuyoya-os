from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app import worker
from app.config import Settings
from app.models import Order, OrderEvent, OrderStatus
from app.services.dispatch import build_request
from app.services.dropi import (
    CarrierQuote,
    DropiCreated,
    DropiOrder,
    Fingerprint,
    NullDropi,
)
from app.services.dropi_errors import (
    DropiAuthError,
    DropiNoFunds,
    DropiRejected,
    DropiUnavailable,
)
from app.services.risk import assess
from tests.test_whatsapp import FakeWhatsApp, make_order, wa_settings


class FakeDropi:
    configured = True

    def __init__(self, quotes=None, fingerprint=None, fail_create=False, create_errors=(),
                 quote_error=None, find_error=None, fingerprint_error=None):
        self.quotes = quotes if quotes is not None else [CarrierQuote("ENVIA", 15000, 7)]
        self.create_errors = list(create_errors)  # raised one per create_order call
        self.quote_error = quote_error
        self.find_error = find_error
        self.fingerprint_error = fingerprint_error
        self.log: list[str] = []
        self._fingerprint = fingerprint
        self.fail_create = fail_create
        self.created = []
        self.existing = []

    async def get_orders(self, ids):
        return []

    async def wallet_balance(self):
        return 100000

    async def quote_shipping(self, city, department, products):
        if self.quote_error:
            raise self.quote_error
        return self.quotes

    async def fingerprint(self, phone):
        if self.fingerprint_error:
            raise self.fingerprint_error
        return self._fingerprint

    async def find_orders(self, phone, name="", days=10):
        self.log.append("find")
        if self.find_error:
            raise self.find_error
        return self.existing

    async def create_order(self, request):
        self.log.append("create")
        if self.create_errors:
            raise self.create_errors.pop(0)
        if self.fail_create:
            raise TimeoutError("network")
        self.created.append(request)
        return DropiCreated("D-900", "PENDIENTE")


async def load(session_factory, order_id) -> Order:
    from sqlalchemy.orm import selectinload

    async with session_factory() as s:
        return (
            await s.execute(
                select(Order).where(Order.id == order_id).options(selectinload(Order.events))
            )
        ).scalar_one()


def settings(**kw) -> Settings:
    return wa_settings(**kw)


async def test_ok_picks_cheapest_carrier(session_factory):
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    dropi = FakeDropi([CarrierQuote("ENVIA", 40000, 1), CarrierQuote("COORD", 21730, 4)])
    verdict = await assess(await load(session_factory, order_id), dropi, settings())
    assert verdict.ok and verdict.data["carrier"] == "COORD" and verdict.data["carrier_id"] == 4


QUOTES = [
    CarrierQuote("COORDINADORA", 21730, 5),
    CarrierQuote("INTERRAPIDISIMO", 23470, 3),
    CarrierQuote("ENVIA", 41027, 2),
]


async def office_order(session_factory, address):
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    order = await load(session_factory, order_id)
    order.address1 = address
    return order


async def test_office_pickup_uses_the_carrier_named_in_the_address(session_factory):
    """The rule is cheapest, except an office pickup: the named carrier is the one with office."""
    order = await office_order(session_factory, "Reclama en oficina Interrapidísimo Andes")
    verdict = await assess(order, FakeDropi(QUOTES), settings())
    assert verdict.ok
    assert (verdict.data["carrier"], verdict.data["carrier_id"]) == ("INTERRAPIDISIMO", 3)
    assert verdict.data["freight"] == 23470 and verdict.data["office_pickup"] is True


async def test_office_pickup_accepts_a_misspelled_carrier(session_factory):
    order = await office_order(session_factory, "Recoger en oficina Interrapidismo")
    verdict = await assess(order, FakeDropi(QUOTES), settings())
    assert verdict.ok and verdict.data["carrier_id"] == 3


async def test_office_pickup_without_a_carrier_uses_the_cheapest_with_its_own_branch(
    session_factory,
):
    """Dropi marks a carrier that reships to the town ("REEXPEDIDO"): it has no office there."""
    quotes = [
        CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO"),
        CarrierQuote("COORDINADORA", 21730, 5),
        CarrierQuote("INTERRAPIDISIMO", 23470, 3),
        CarrierQuote("TCC", 18000, 10, trajectory="OTRAS POBLACIONES"),
    ]
    order = await office_order(session_factory, "Recoger en oficina del pueblo")
    verdict = await assess(order, FakeDropi(quotes), settings())
    assert verdict.ok and verdict.data["carrier"] == "COORDINADORA"
    assert verdict.level == "yellow" and "sede propia" in verdict.note


async def test_office_pickup_where_no_carrier_has_a_branch_waits_for_the_owner(session_factory):
    quotes = [CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO")]
    order = await office_order(session_factory, "Recoger en oficina del pueblo")
    verdict = await assess(order, FakeDropi(quotes), settings())
    assert not verdict.ok and verdict.level == "yellow"
    assert verdict.reason.startswith("recogida en oficina sin transportadora")
    assert "ENVIA" in verdict.reason


async def test_home_delivery_ignores_a_carrier_word_elsewhere(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, FakeDropi(QUOTES), settings())
    assert verdict.ok and verdict.data["carrier_id"] == 5 and "office_pickup" not in verdict.data


async def test_r4_blocks_when_return_loss_exceeds_cap(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi([CarrierQuote("ENVIA", 40147, 1)])
    verdict = await assess(order, dropi, settings())
    assert not verdict.ok and verdict.reason.startswith("R4")


async def test_r4_cap_and_factor_are_configurable(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi([CarrierQuote("ENVIA", 20000, 1)])
    assert (await assess(order, dropi, settings())).ok  # 20.000 <= 30.000
    assert not (await assess(order, dropi, settings(return_loss_factor=2.0))).ok  # 40.000
    assert (await assess(order, dropi, settings(max_return_loss=50000, return_loss_factor=2.0))).ok


async def test_no_coverage_blocks(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, FakeDropi([]), settings())
    assert not verdict.ok and "ninguna transportadora" in verdict.reason


async def test_r3_return_probability(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    risky = FakeDropi(fingerprint=Fingerprint(10, 80, "Alto"))
    verdict = await assess(order, risky, settings())
    assert not verdict.ok and verdict.reason.startswith("R3")
    unknown = FakeDropi(fingerprint=Fingerprint(0, 0, "Sin registro"))
    assert (await assess(order, unknown, settings())).ok  # no data is not a bad buyer
    assert (await assess(order, FakeDropi(fingerprint=Fingerprint(60, 30)), settings())).ok


async def test_buyer_that_returns_more_than_receives_is_red(session_factory):
    """Owner's profile rule: returns must not outnumber deliveries, even under the R3 limit."""
    order = await load(session_factory, await make_order(session_factory))
    risky = FakeDropi(fingerprint=Fingerprint(30, 50, "Probable"))
    verdict = await assess(order, risky, settings())
    assert not verdict.ok and verdict.level == "red"
    assert verdict.reason.startswith("R3: devuelve más de lo que recibe")
    even = await assess(order, FakeDropi(fingerprint=Fingerprint(50, 50)), settings())
    assert even.ok  # equal returns and deliveries is acceptable


async def test_r6_expensive_freight_needs_reliable_buyer(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    pricey = [CarrierQuote("ENVIA", 27000, 1)]
    unreliable = FakeDropi(pricey, Fingerprint(40, 60, "Probable"))
    verdict = await assess(order, unreliable, settings())
    assert not verdict.ok and verdict.reason.startswith("R6")
    assert (await assess(order, FakeDropi(pricey, Fingerprint(50, 40)), settings())).ok
    cheap = FakeDropi([CarrierQuote("COORD", 21730, 5)], Fingerprint(60, 40, "Probable"))
    assert (await assess(order, cheap, settings())).ok  # freight under the limit: R6 does not apply
    no_data = FakeDropi(pricey, Fingerprint(0, 0, "Sin registro"))
    assert (await assess(order, no_data, settings())).ok


async def test_unmapped_product_blocks(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    order.raw = {"line_items": [{"title": "Otra cosa", "price": "1000", "quantity": 1}]}
    assert not (await assess(order, FakeDropi(), settings())).ok


async def test_not_configured_skips_rules(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    assert (await assess(order, NullDropi(), settings())).ok


def patch_worker(monkeypatch, session_factory, dropi):
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "get_settings", lambda: settings())
    monkeypatch.setattr(worker, "get_dropi", lambda: dropi)
    monkeypatch.setattr(worker, "get_whatsapp", lambda: FakeWhatsApp())


async def test_blocked_order_still_gets_its_confirmation_and_is_held_at_dispatch(
    session_factory, monkeypatch
):
    """The risk rules decide whether an order ships, never whether the customer is written to."""
    from tests.test_whatsapp import at

    dropi = FakeDropi([CarrierQuote("ENVIA", 45000, 1)])
    patch_worker(monkeypatch, session_factory, dropi)
    monkeypatch.setattr(worker, "datetime", at(15))
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    assert await worker.send_confirmation({}, order_id) == "sent"
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.AWAITING_CONFIRMATION
    assert "despacho en espera: R4" in order.status_reason
    # The customer says yes: the order is held for the owner instead of being created.
    async with session_factory() as s:
        (await s.get(Order, order_id)).status = OrderStatus.CONFIRMED
        await s.commit()
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION
    assert order.status_reason.startswith("R4") and "ya confirmó" in order.status_reason
    assert dropi.created == []


async def test_owner_override_releases_a_held_order(session_factory, monkeypatch):
    dropi = FakeDropi()
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        s.add(OrderEvent(order_id=order_id, type="risk_assessed", source="system",
                         data={"ok": False, "reason": "R3: comprador con 100% de devoluciones"}))
        await s.flush()
        s.add(OrderEvent(order_id=order_id, type="owner_action", source="owner",
                         data={"action": "confirm"}))
        await s.commit()
    await worker.dispatch_confirmed({})
    assert len(dropi.created) == 1


async def test_dispatch_creates_order_in_dropi(session_factory, monkeypatch):
    dropi = FakeDropi()
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        s.add(OrderEvent(order_id=order_id, type="risk_assessed", source="system",
                         data={"ok": True, "carrier": "ENVIA", "carrier_id": 7}))
        order = await s.get(Order, order_id)
        order.raw = {"line_items": [{"title": "Crema Candela 300 ml", "price": "44950",
                                     "quantity": 2}]}
        await s.commit()
    assert await worker.dispatch_confirmed({}) == 1
    req = dropi.created[0]
    assert (req.name, req.surname, req.phone, req.carrier_id) == ("Ana", "Pérez", "3001112233", 7)
    assert req.products == [{"id": 2106565, "price": 44950.0, "quantity": 2}]
    assert req.shop_order_number == "#1"
    assert req.address == "Calle 10 # 20-30, Barrio Laureles, apto 301"
    order = await load(session_factory, order_id)
    # Dropi answers PENDIENTE: confirmed there, the guide is still to come
    assert (order.status, order.dropi_order_id) == (OrderStatus.AWAITING_GUIDE, "D-900")
    assert order.dropi_status == "PENDIENTE"
    assert await worker.dispatch_confirmed({}) == 0  # never created twice
    calls = [e.data["tool"] for e in order.events if e.type == "tool_call"]
    assert calls == ["list_orders", "create_order"]
    assert all(e.source == "dispatch" and e.data["server"] == "dropi"
               for e in order.events if e.type == "tool_call")


async def test_dispatch_failure_goes_to_exception_not_retry(session_factory, monkeypatch):
    patch_worker(monkeypatch, session_factory, FakeDropi(fail_create=True))
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION and "verifica en Dropi" in order.status_reason


async def test_dispatch_idle_without_dropi(session_factory, monkeypatch):
    patch_worker(monkeypatch, session_factory, NullDropi())
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    assert await worker.dispatch_confirmed({}) == 0
    assert (await load(session_factory, order_id)).status == OrderStatus.CONFIRMED


def test_build_request_needs_surname(session_factory):
    items = [{"title": "Candela", "price": "1", "quantity": 1}]
    order = Order(customer_name="Ana", raw={"line_items": items}, phone="+573001112233")
    assert build_request(order, settings()) == "falta el apellido"


# --- typed errors, retries and warnings ----------------------------------------------------

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def at_time(monkeypatch, when):
    monkeypatch.setattr(worker, "_now", lambda: when)


def events_of(order, type_):
    return [e for e in order.events if e.type == type_]


async def confirmed_order(session_factory):
    return await make_order(session_factory, status=OrderStatus.CONFIRMED)


async def test_rejected_goes_to_exception_with_full_detail_and_is_not_retried(
    session_factory, monkeypatch
):
    detail = "ciudad no válida para el departamento " + "x" * 300
    dropi = FakeDropi(create_errors=[DropiRejected("Dropi no creó el pedido: ciudad", detail)])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION
    assert order.status_reason.startswith("Dropi rechazó el pedido: ciudad no válida")
    assert order.status_reason.endswith("vuelve a confirmar")
    [failed] = events_of(order, "dropi_create_failed")
    assert failed.data["kind"] == "rejected" and failed.data["detail"] == detail
    call = [e for e in events_of(order, "tool_call") if e.data["tool"] == "create_order"][0]
    assert call.data["ok"] is False and call.data["error"] == detail
    assert len(call.data["summary"]) <= 140
    assert await worker.dispatch_confirmed({}) == 0  # EXCEPTION is not picked up again
    assert dropi.log.count("create") == 1


async def test_core_rejected_retries_on_its_own_then_goes_to_exception(
    session_factory, monkeypatch
):
    """Dropi's reasonless "core rejected" is tried again (2 and 10 min) before asking the owner."""
    errors = [DropiRejected("Dropi no creó el pedido", "core rejected the request")] * 3
    dropi = FakeDropi(create_errors=errors)
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    assert [e.data["attempt"] for e in events_of(order, "dropi_create_retry")] == [1]
    at_time(monkeypatch, T0 + timedelta(minutes=3))
    await worker.dispatch_confirmed({})
    at_time(monkeypatch, T0 + timedelta(minutes=14))
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert dropi.log == ["find", "create"] * 3
    assert order.status == OrderStatus.EXCEPTION
    [failed] = events_of(order, "dropi_create_failed")
    assert failed.data["kind"] == "rejected" and failed.data["attempts"] == 3


async def test_core_rejected_then_accepted_dispatches(session_factory, monkeypatch):
    dropi = FakeDropi(create_errors=[DropiRejected("Dropi no creó", "core rejected the request")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    at_time(monkeypatch, T0 + timedelta(minutes=3))
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, order_id)
    assert order.dropi_order_id is not None and order.status != OrderStatus.EXCEPTION


async def test_empty_wallet_says_so_and_is_not_retried(session_factory, monkeypatch):
    """Dropi COD needs wallet balance >= freight: the order explains it and waits for a top-up."""
    detail = (
        "core rejected the request: No posee saldo suficiente en la wallet, "
        "monto mínimo requerido: 21730"
    )
    dropi = FakeDropi(create_errors=[DropiNoFunds("Dropi sin saldo", detail, minimum=21730)])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION
    assert order.status_reason == (
        "Dropi sin saldo en la wallet (mínimo $21.730): recárgala y vuelve a confirmar"
    )
    [failed] = events_of(order, "dropi_create_failed")
    assert failed.data["kind"] == "no_funds" and failed.data["minimum"] == 21730
    assert dropi.log.count("create") == 1


async def test_transient_failure_retries_with_backoff_then_gives_up(session_factory, monkeypatch):
    errors = [DropiUnavailable("Dropi tardó demasiado en responder") for _ in range(3)]
    dropi = FakeDropi(create_errors=errors)
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)

    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    [retry] = events_of(order, "dropi_create_retry")
    assert retry.data["attempt"] == 1 and retry.data["max"] == 3
    assert retry.data["retry_after"] == (T0 + timedelta(minutes=2)).isoformat()
    assert dropi.log == ["find", "create"]

    await worker.dispatch_confirmed({})  # same instant: backing off, no calls, no traces
    assert dropi.log == ["find", "create"]
    assert len((await load(session_factory, order_id)).events) == len(order.events)

    at_time(monkeypatch, T0 + timedelta(minutes=3))
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert [e.data["attempt"] for e in events_of(order, "dropi_create_retry")] == [1, 2]
    assert dropi.log == ["find", "create", "find", "create"]

    at_time(monkeypatch, T0 + timedelta(minutes=11))  # second wait is 10 min from minute 3
    await worker.dispatch_confirmed({})
    assert dropi.log == ["find", "create", "find", "create"]

    at_time(monkeypatch, T0 + timedelta(minutes=14))
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert dropi.log == ["find", "create"] * 3  # find_orders always comes before create_order
    assert order.status == OrderStatus.EXCEPTION
    assert order.status_reason == (
        "Dropi no respondió tras 3 intentos: verifica en Dropi que no exista antes de repetir"
    )
    [failed] = events_of(order, "dropi_create_failed")
    assert failed.data["kind"] == "transient" and failed.data["attempts"] == 3


async def test_reconfirming_restarts_the_attempt_count(session_factory, monkeypatch):
    dropi = FakeDropi(create_errors=[DropiUnavailable("caído")] * 5)
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    async with session_factory() as s:  # the owner confirms again
        order = await s.get(Order, order_id)
        s.add(OrderEvent(order_id=order_id, type="status_changed", source="panel",
                         data={"from": "exception", "to": "confirmed", "reason": "otra vez"}))
        order.status = OrderStatus.CONFIRMED
        await s.commit()
    at_time(monkeypatch, T0 + timedelta(minutes=5))
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    last = events_of(order, "dropi_create_retry")[-1]
    assert last.data["attempt"] == 1  # counted from the last confirmation


async def test_transient_then_found_in_dropi_links_without_creating(session_factory, monkeypatch):
    dropi = FakeDropi(create_errors=[DropiUnavailable("se cortó la conexión")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    # the first attempt did reach Dropi: the next look finds the order
    dropi.existing = [DropiOrder("D-55", "PENDIENTE")]
    at_time(monkeypatch, T0 + timedelta(minutes=3))
    assert await worker.dispatch_confirmed({}) == 1
    order = await load(session_factory, order_id)
    assert order.dropi_order_id == "D-55"
    assert dropi.log == ["find", "create", "find"] and dropi.created == []
    assert events_of(order, "dropi_linked")


async def test_dead_session_keeps_confirmed_and_warns_once(session_factory, monkeypatch):
    dropi = FakeDropi(create_errors=[DropiAuthError("Dropi rechazó la sesión (401)")] * 3)
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    at_time(monkeypatch, T0)
    await worker.dispatch_confirmed({})
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    assert len(events_of(order, "dropi_auth_failed")) == 1
    assert not events_of(order, "dropi_create_retry")  # auth never consumes attempts
    call = [e for e in events_of(order, "tool_call") if e.data["tool"] == "create_order"]
    assert call[0].data["ok"] is False and "401" in call[0].data["error"]


async def test_dead_session_when_looking_up_orders(session_factory, monkeypatch):
    dropi = FakeDropi(find_error=DropiAuthError("sesión caída"))
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await confirmed_order(session_factory)
    await worker.dispatch_confirmed({})
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    assert len(events_of(order, "dropi_auth_failed")) == 1
    assert "create" not in dropi.log
    dropi.find_error = None  # reconnected: the next minute goes through
    assert await worker.dispatch_confirmed({}) == 1
    assert (await load(session_factory, order_id)).dropi_order_id == "D-900"


async def test_unknown_error_keeps_the_old_behavior_with_kind(session_factory, monkeypatch):
    patch_worker(monkeypatch, session_factory, FakeDropi(create_errors=[ValueError("raro")]))
    order_id = await confirmed_order(session_factory)
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION and "verifica en Dropi" in order.status_reason
    [failed] = events_of(order, "dropi_create_failed")
    assert failed.data["kind"] == "unknown" and failed.data["detail"] == "raro"


async def test_trace_error_is_sanitized_and_capped(session_factory, monkeypatch):
    err = DropiRejected("no", "teléfono 3001235678 " + "z" * 800)
    patch_worker(monkeypatch, session_factory, FakeDropi(create_errors=[err]))
    order_id = await confirmed_order(session_factory)
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    call = [e for e in events_of(order, "tool_call") if e.data["tool"] == "create_order"][0]
    assert len(call.data["error"]) <= 500 and "3001235678" not in call.data["error"]
    ok_call = [e for e in events_of(order, "tool_call") if e.data["tool"] == "list_orders"][0]
    assert "error" not in ok_call.data


# --- R4 when Dropi fails to quote --------------------------------------------------------------


async def test_quote_failure_skips_r4_with_a_warning(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    error = DropiRejected("quote_shipping: ciudad sin DANE", "ciudad sin DANE para 3001235678")
    verdict = await assess(order, FakeDropi(quote_error=error), settings())
    assert verdict.ok and verdict.warning.startswith("R4 sin verificar")
    assert "ciudad sin DANE" in verdict.warning and "3001235678" not in verdict.warning
    assert verdict.data["quote_error"].startswith("ciudad sin DANE")
    assert "carrier" not in verdict.data
    clean = await assess(order, FakeDropi(), settings())
    assert clean.ok and clean.warning == ""


async def test_quote_failure_still_applies_r3(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi(
        quote_error=DropiUnavailable("caído"), fingerprint=Fingerprint(10, 80, "Alto")
    )
    verdict = await assess(order, dropi, settings())
    assert not verdict.ok and verdict.reason.startswith("R3")
    assert verdict.warning.startswith("R4 sin verificar")


async def test_confirmation_with_quote_error_records_warning_and_goes_on(
    session_factory, monkeypatch
):
    from tests.test_whatsapp import at

    dropi = FakeDropi(quote_error=DropiUnavailable("Dropi tardó demasiado en responder"))
    patch_worker(monkeypatch, session_factory, dropi)
    monkeypatch.setattr(worker, "datetime", at(15))
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    assert await worker.send_confirmation({}, order_id) == "sent"
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.AWAITING_CONFIRMATION
    [warning] = events_of(order, "risk_warning")
    assert warning.data["rule"] == "R4" and warning.data["message"].startswith("R4 sin verificar")
    assert "quote_error" in warning.data


async def test_fingerprint_failure_leaves_an_r3_warning(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    dropi = FakeDropi(fingerprint_error=DropiUnavailable("caído"))
    verdict = await assess(order, dropi, settings())
    assert verdict.ok
    assert verdict.warning.startswith("R3 sin verificar")
    assert "fingerprint_error" in verdict.data


async def test_no_fingerprint_history_is_not_a_warning(session_factory):
    order = await load(session_factory, await make_order(session_factory))
    verdict = await assess(order, FakeDropi(fingerprint=None), settings())
    assert verdict.ok and verdict.warning == ""


async def test_confirmation_with_fingerprint_error_records_r3_warning(
    session_factory, monkeypatch
):
    from tests.test_whatsapp import at

    dropi = FakeDropi(fingerprint_error=DropiUnavailable("Dropi tardó demasiado en responder"))
    patch_worker(monkeypatch, session_factory, dropi)
    monkeypatch.setattr(worker, "datetime", at(15))
    order_id = await make_order(session_factory, status=OrderStatus.VALIDATED)
    assert await worker.send_confirmation({}, order_id) == "sent"
    order = await load(session_factory, order_id)
    [warning] = events_of(order, "risk_warning")
    assert warning.data["rule"] == "R3" and warning.data["message"].startswith("R3 sin verificar")


# --- dispatch never leaves the carrier to Dropi ---


async def _confirmed_unassessed(session_factory, address1=None) -> int:
    """A confirmed order a person moved forward from needs_info/exception: no risk_assessed."""
    order_id = await make_order(session_factory, status=OrderStatus.CONFIRMED)
    async with session_factory() as s:
        order = await s.get(Order, order_id)
        order.raw = {"line_items": [{"title": "Crema Candela 300 ml", "price": "44950",
                                     "quantity": 2}]}
        if address1:
            order.address1 = address1
        await s.commit()
    return order_id


async def test_unassessed_confirmed_order_gets_the_cheapest_carrier(session_factory, monkeypatch):
    dropi = FakeDropi([CarrierQuote("ENVIA", 40000, 1), CarrierQuote("COORD", 21730, 4)])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(session_factory)
    assert await worker.dispatch_confirmed({}) == 1
    assert dropi.created[0].carrier_id == 4
    order = await load(session_factory, order_id)
    selected = [e for e in order.events if e.type == "carrier_selected"]
    assert len(selected) == 1 and selected[0].source == "system"
    assert selected[0].data["carrier"] == "COORD" and selected[0].data["carrier_id"] == 4
    assert selected[0].data["cost"] == 21730
    assert not [e for e in order.events if e.type == "risk_assessed"]  # no fake assessment
    assert order.carrier == "COORD"


async def test_assessed_carrier_is_kept_without_a_new_quote(session_factory, monkeypatch):
    dropi = FakeDropi(quote_error=DropiUnavailable("down"))
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(session_factory)
    async with session_factory() as s:
        s.add(OrderEvent(order_id=order_id, type="risk_assessed", source="system",
                         data={"ok": True, "carrier": "ENVIA", "carrier_id": 7}))
        await s.commit()
    assert await worker.dispatch_confirmed({}) == 1
    assert dropi.created[0].carrier_id == 7
    order = await load(session_factory, order_id)
    assert not [e for e in order.events if e.type == "carrier_selected"]


async def test_unassessed_office_pickup_uses_the_direct_carrier(session_factory, monkeypatch):
    quotes = [
        CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO"),
        CarrierQuote("COORDINADORA", 21730, 5),
        CarrierQuote("INTERRAPIDISIMO", 23470, 3),
    ]
    dropi = FakeDropi(quotes)
    patch_worker(monkeypatch, session_factory, dropi)
    await _confirmed_unassessed(session_factory, address1="Recoger en oficina del pueblo")
    assert await worker.dispatch_confirmed({}) == 1
    assert dropi.created[0].carrier_id == 5


async def test_unassessed_order_without_quotes_goes_to_exception(session_factory, monkeypatch):
    dropi = FakeDropi(quotes=[])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(session_factory)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION
    assert order.status_reason.startswith("no se pudo elegir transportadora:")
    assert "vuelve a confirmar" in order.status_reason
    assert "create" not in dropi.log and dropi.created == []


async def test_unassessed_order_with_quote_error_goes_to_exception(session_factory, monkeypatch):
    dropi = FakeDropi(quote_error=DropiRejected("sin cobertura", "sin cobertura"))
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(session_factory)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION
    assert "no se pudo elegir transportadora" in order.status_reason
    assert "create" not in dropi.log


async def test_unassessed_order_waits_when_dropi_is_down_for_a_moment(session_factory, monkeypatch):
    """A timeout while quoting is transient: the order stays confirmed and is tried next minute."""
    dropi = FakeDropi(quote_error=DropiUnavailable("timeout"))
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(session_factory)
    assert await worker.dispatch_confirmed({}) == 0
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.CONFIRMED
    assert "create" not in dropi.log


async def test_office_pickup_without_direct_carrier_goes_to_exception(session_factory, monkeypatch):
    dropi = FakeDropi([CarrierQuote("ENVIA", 15000, 2, trajectory="REEXPEDIDO")])
    patch_worker(monkeypatch, session_factory, dropi)
    order_id = await _confirmed_unassessed(
        session_factory, address1="Recoger en oficina del pueblo"
    )
    await worker.dispatch_confirmed({})
    order = await load(session_factory, order_id)
    assert order.status == OrderStatus.EXCEPTION and "sede propia" in order.status_reason
    assert dropi.created == []
