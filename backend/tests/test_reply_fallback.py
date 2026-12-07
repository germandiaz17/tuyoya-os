from types import SimpleNamespace

from app.config import Settings
from app.services.reply_fallback import apply_reply, looks_like_address, looks_like_surname
from app.services.validation import OrderFacts, missing_fields

SETTINGS = Settings()


def order(**kw):
    base = dict(
        customer_name="Danny Pérez", phone="+573001112233", department="Tolima", city="Ibagué",
        address1="Arboleda campestre", address2="",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def missing_of(o) -> list[str]:
    return missing_fields(OrderFacts(o.customer_name, o.phone, o.department, o.city,
                                     o.address1, o.address2))


def test_danny_reply_is_appended_to_address2():
    o = order()
    result = apply_reply(o, "Arboleda campestre Conjuntos Payande Torre 19 apto 204",
                         missing_of(o), SETTINGS)
    assert result is not None and result.kind == "address"
    assert result.changes == {"address2": "Arboleda campestre Conjuntos Payande Torre 19 apto 204"}


def test_address_is_appended_to_existing_address2():
    o = order(address2="Conjunto Payande")
    result = apply_reply(o, "torre 19 apto 204", missing_of(o), SETTINGS)
    assert result is not None
    assert result.changes == {"address2": "Conjunto Payande, torre 19 apto 204"}


def test_full_street_address_replaces_address1_when_appending_does_not_work():
    o = order(address1="Jardín", address2="")
    result = apply_reply(o, "Calle 10 # 20-30 barrio Centro", missing_of(o), SETTINGS)
    assert result is not None
    # (a) address2 only would leave address1 "Jardín" incomplete; (b) fixes it.
    assert result.changes == {"address1": "Calle 10 # 20-30 barrio Centro"}


def test_address_replaces_a_bad_address2_when_needed():
    o = order(address1="Jardín", address2="ref. casa azul esquina tienda")
    result = apply_reply(o, "Calle 10 # 20-30 barrio Centro", missing_of(o), SETTINGS)
    assert result is not None
    assert result.changes["address1"] == "Calle 10 # 20-30 barrio Centro"


def test_candidate_c_clears_address2_when_it_breaks_the_new_address():
    # address2 is a bare unit: with the street address as address1 it still has no barrio
    # unless the text itself carries one, so (b) fails on "barrio" only if the text has none.
    o = order(address1="Jardín", address2="Barrio Laureles")
    result = apply_reply(o, "Carrera 5 # 12-30", missing_of(o), SETTINGS)
    assert result is not None
    assert result.changes == {"address1": "Carrera 5 # 12-30"}


def test_thanks_changes_nothing():
    o = order()
    assert apply_reply(o, "ok gracias", missing_of(o), SETTINGS) is None


def test_single_word_or_long_text_is_not_an_address():
    assert not looks_like_address("Bogotá")
    assert not looks_like_address("calle " + "x " * 120)
    assert not looks_like_address("muchas gracias por todo")
    assert looks_like_address("Conjunto Payande")
    assert looks_like_address("mi casa 5")


def test_address_that_still_fails_validation_changes_nothing():
    o = order(address1="Jardín", address2="")
    assert apply_reply(o, "calle 5", missing_of(o), SETTINGS) is None


def test_surname_is_appended_to_the_name():
    o = order(customer_name="Martha", address1="Calle 10 # 20-30", address2="Barrio Laureles")
    assert missing_of(o) == ["apellido"]
    result = apply_reply(o, "  Rodríguez Gómez ", missing_of(o), SETTINGS)
    assert result is not None and result.kind == "surname"
    assert result.changes == {"customer_name": "Martha Rodríguez Gómez"}


def test_surname_rejects_digits_courtesies_and_long_text():
    o = order(customer_name="Martha")
    for text in ("ok gracias", "Rodríguez 123", "buenas tardes", "uno dos tres cuatro",
                 "Rodríguez de la Torre Gómez Pérez"):
        assert apply_reply(o, text, ["apellido"], SETTINGS) is None
    assert not looks_like_surname("")


def test_surname_only_applies_when_it_is_the_only_missing_field():
    o = order(customer_name="Martha", address1="Jardín")
    assert apply_reply(o, "Rodríguez", ["apellido", "dirección completa"], SETTINGS) is None
    assert apply_reply(o, "Rodríguez", [], SETTINGS) is None
