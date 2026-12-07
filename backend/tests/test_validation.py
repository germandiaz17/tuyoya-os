from app.models import Order, OrderStatus
from app.services.validation import OrderFacts, Outcome, validate
from app.worker import process_new_order

BLOCKED = ["amazonas", "san andres", "providencia"]


def facts(**kw) -> OrderFacts:
    base = dict(
        customer_name="Laura Prueba",
        phone="+573000000304",
        department="Cundinamarca",
        city="Bogotá",
        address1="Av calle 17 # 126 23",
        address2="Barrio Hayuelos, apt 1304 torre 1",
    )
    base.update(kw)
    return OrderFacts(**base)


def test_complete_order_is_ok():
    assert validate(facts(), BLOCKED).outcome == Outcome.OK


def test_blocked_department_with_accents():
    r = validate(facts(department="Archipiélago de San Andrés", city="San Andrés"), BLOCKED)
    assert (r.outcome, r.rule) == (Outcome.EXCEPTION, "R1")


def test_blocked_by_city_only():
    assert validate(facts(city="Leticia, Amazonas"), BLOCKED).rule == "R1"


def test_one_word_address_needs_info():
    r = validate(facts(address1="Jardín"), BLOCKED)
    assert r.outcome == Outcome.NEEDS_INFO
    assert r.missing == ["dirección completa"]


def test_missing_surname_and_phone():
    r = validate(facts(customer_name="Martha", phone=None), BLOCKED)
    assert r.missing == ["apellido", "teléfono"]


def test_free_text_city_with_digits_flags_r2():
    r = validate(facts(city="Bogota 123"), BLOCKED)
    assert (r.rule, r.missing) == ("R2", ["ciudad"])


def test_rural_address_without_number_is_accepted():
    assert validate(facts(address1="Vereda La Esperanza finca El Roble"), BLOCKED).outcome == (
        Outcome.OK
    )


async def _make_order(session_factory, **kw) -> int:
    async with session_factory() as s:
        order = Order(
            shopify_id=kw.pop("shopify_id", 1),
            shopify_name="#1",
            customer_name=kw.pop("customer_name", "Ana Pérez"),
            phone=kw.pop("phone", "+573001112233"),
            department=kw.pop("department", "Antioquia"),
            city=kw.pop("city", "Medellín"),
            address1=kw.pop("address1", "Calle 10 # 20-30"),
            address2=kw.pop("address2", "Barrio Laureles"),
            events=[],
        )
        s.add(order)
        await s.commit()
        return order.id


async def test_worker_marks_valid_order(session_factory, monkeypatch):
    monkeypatch.setattr("app.worker.SessionLocal", session_factory)
    order_id = await _make_order(session_factory)
    assert await process_new_order({}, order_id) == "validated"
    async with session_factory() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.VALIDATED


async def test_worker_sends_blocked_zone_to_exception_and_is_idempotent(
    session_factory, monkeypatch
):
    monkeypatch.setattr("app.worker.SessionLocal", session_factory)
    order_id = await _make_order(session_factory, department="Amazonas", city="Leticia")
    assert await process_new_order({}, order_id) == "exception"
    assert await process_new_order({}, order_id) == "skipped"


# ---- address formats -------------------------------------------------------------------------


def test_street_without_plate_number_needs_full_address():
    r = validate(facts(address1="Calle 10 # 20"), BLOCKED)
    assert r.missing == ["dirección completa"]


def test_street_formats_accepted():
    for address in ("Cra 5 12-30", "Calle 45B # 12 - 30", "Av. Boyacá No 64C-30", "KR 7 N 45 10"):
        assert validate(facts(address1=address), BLOCKED).outcome == Outcome.OK, address


def test_block_address_needs_house_number():
    assert validate(facts(address1="Mz 4 casa 12"), BLOCKED).outcome == Outcome.OK
    assert validate(facts(address1="Manzana 4"), BLOCKED).missing == ["dirección completa"]


def test_barrio_required_unless_rural_or_disabled():
    no_barrio = facts(address2="Apto 301 torre 2")
    assert validate(no_barrio, BLOCKED).missing == ["barrio"]
    assert validate(no_barrio, BLOCKED, require_neighborhood=False).outcome == Outcome.OK
    assert validate(facts(address2="Los Pinos"), BLOCKED).outcome == Outcome.OK
    assert validate(facts(address1="Calle 5 # 3-20 barrio Centro", address2=""), BLOCKED).outcome \
        == Outcome.OK
    rural = facts(address1="Vereda La Palma finca El Roble", address2="")
    assert validate(rural, BLOCKED).outcome == Outcome.OK


def test_descriptive_address_needs_enough_detail():
    short = facts(address1="Barrio Centro", address2="")
    assert validate(short, BLOCKED).missing == ["dirección completa"]
    long = facts(address1="Barrio El Centro casa azul frente a la iglesia", address2="")
    assert validate(long, BLOCKED).outcome == Outcome.OK


def test_office_pickup_is_complete_without_barrio():
    from app.services.validation import OrderFacts, missing_fields

    for a1, a2 in [
        ("Interapidisimo", "Interrapidisimo nemocon"),
        ("Reclama en oficina Servientrega", ""),
        ("Recoge en la oficina", "centro"),
    ]:
        facts = OrderFacts("Marta Prueba", "+573000000305", "Cundinamarca", "Nemocon", a1, a2)
        assert missing_fields(facts) == [], (a1, a2)


def test_plain_oficina_is_not_pickup():
    from app.services.validation import address_kind

    assert address_kind("Calle 10 # 20-30", "Oficina 301") == "street"


def test_glued_street_type():
    from app.services.validation import address_is_complete, address_kind

    assert address_kind("Cll65#73a-03") == "street"
    assert address_is_complete("Cll65#73a-03", "Boyaca real apartamento 2 piso")
    assert address_is_complete("Cra5 12 30", "")


# --- R5: residential complexes (address1 + address2 together) ---


def test_gated_complex_split_across_address_lines_is_ok():
    r = validate(
        facts(
            city="Ibagué",
            address1="Arboleda campestre",
            address2="Conjunto Payande torre 19 apto 204",
        ),
        BLOCKED,
    )
    assert r.outcome == Outcome.OK


def test_complex_reply_in_address1_with_plural_word_is_ok():
    r = validate(
        facts(address1="Arboleda campestre Conjuntos Payande Torre 19 apto 204", address2=""),
        BLOCKED,
    )
    assert r.outcome == Outcome.OK


def test_complex_word_alone_needs_info():
    r = validate(facts(address1="Conjunto", address2=""), BLOCKED)
    assert r.outcome == Outcome.NEEDS_INFO
    assert "dirección completa" in r.missing


def test_complex_without_name_needs_info():
    r = validate(facts(address1="Conjunto torre 5", address2=""), BLOCKED)
    assert "dirección completa" in r.missing


def test_complex_name_without_unit_number_needs_info():
    r = validate(facts(address1="Arboleda campestre", address2=""), BLOCKED)
    assert "dirección completa" in r.missing


def test_conjunto_still_counts_as_neighborhood():
    from app.services.validation import has_neighborhood

    assert has_neighborhood("Arboleda campestre", "Conjunto Payande torre 19 apto 204")
