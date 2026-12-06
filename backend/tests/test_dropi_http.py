import json

import httpx
import pytest

from app.config import Settings
from app.services.dropi import DropiOrderRequest
from app.services.dropi_http import DropiError, HttpDropi


def make(handler, **overrides) -> HttpDropi:
    settings = Settings(
        dropi_integration_key="KEY123", dropi_sender_dane="17001000", **overrides
    )
    client = httpx.AsyncClient(
        base_url="https://test-api.dropi.co/integrations",
        transport=httpx.MockTransport(handler),
    )
    return HttpDropi(settings, client)


def request() -> DropiOrderRequest:
    return DropiOrderRequest(
        name="Ana",
        surname="Pérez",
        phone="3001112233",
        address="Calle 10 # 20-30",
        department="Cundinamarca",
        city="Fusagasugá",
        products=[{"id": 2106565, "price": 44950.0, "quantity": 2}],
        shop_order_id="1001",
        shop_order_number="#1001",
        carrier_id=7,
        total_order=89900,
    )


async def test_create_order_sends_the_documented_body():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["key"] = req.headers["dropi-integration-key"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            json={"isSuccess": True, "status": 200, "objects": {"id": 555, "status": "PENDIENTE"}},
        )

    created = await make(handler).create_order(request())
    assert (created.dropi_id, created.status) == ("555", "PENDIENTE")
    assert seen["path"] == "/integrations/orders/myorders"
    assert seen["key"] == "KEY123"
    body = seen["body"]
    assert body["type"] == "FINAL_ORDER" and body["payment_method_id"] == 1
    assert "client_email" in body  # required by Dropi's server even when empty
    assert body["rate_type"] == "CON RECAUDO" and body["total_order"] == 89900
    assert body["state"] == "CUNDINAMARCA" and body["city"] == "FUSAGASUGÁ"
    assert body["shop_order_id"] == "1001" and body["distributionCompany"] == {"id": 7}
    assert body["products"] == [
        {"id": 2106565, "price": 44950, "variation_id": None, "quantity": 2}
    ]


async def test_create_order_error_raises():
    def handler(req):
        return httpx.Response(
            400, json={"isSuccess": False, "status": 400, "message": "Falta campo: surname"}
        )

    with pytest.raises(DropiError, match="Falta campo"):
        await make(handler).create_order(request())


async def test_create_order_without_id_raises():
    def handler(req):
        return httpx.Response(200, json={"isSuccess": True, "objects": {}})

    with pytest.raises(DropiError, match="id"):
        await make(handler).create_order(request())


async def test_network_failure_is_a_dropi_error():
    def handler(req):
        raise httpx.ConnectError("boom")

    with pytest.raises(DropiError, match="no respondió"):
        await make(handler).create_order(request())


async def test_get_orders_reads_status_and_tracking():
    def handler(req):
        if req.url.path.endswith("/1"):
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "objects": {
                        "status": "EN REPARTO",
                        "shipping_guide": "99360058698",
                        "shipping_company": "COORDINADORA",
                    },
                },
            )
        return httpx.Response(404, json={"isSuccess": False, "message": "no existe"})

    orders = await make(handler).get_orders(["1", "2"])
    assert len(orders) == 1
    assert (orders[0].dropi_id, orders[0].status, orders[0].tracking_code) == (
        "1",
        "EN REPARTO",
        "99360058698",
    )


async def test_quote_looks_up_dane_then_quotes():
    calls = []

    def handler(req):
        calls.append(req.url.path.removeprefix("/integrations"))
        if req.url.path.endswith("/department"):
            return httpx.Response(
                200, json={"objects": [{"id": 25, "name": "Cundinamarca"}, {"id": 5, "name": "x"}]}
            )
        if req.url.path.endswith("/trajectory/bycity"):
            assert json.loads(req.content)["department_id"] == 25
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "objects": {
                        "cities": [{"id": 9, "name": "FUSAGASUGA", "cod_dane": "25290000"}]
                    },
                },
            )
        body = json.loads(req.content)
        assert body["ciudad_destino"] == {"cod_dane": "25290000"}
        assert body["ciudad_remitente"] == {"cod_dane": "17001000"}
        assert body["EnvioConCobro"] is True and body["amount"] == 89900
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "objects": [
                    {
                        "transportadora": "VELOCES",
                        "transportadora_id": 6,
                        "objects": {"precioEnvio": 9900, "seguroEnvio": None},
                    },
                    {
                        "transportadora": "SERVIENTREGA",
                        "transportadora_id": 1,
                        "error": "Servientrega temporalmente fuera de servicio.",
                    },
                    {
                        "transportadora": "ENVIA",
                        "transportadora_id": 2,
                        "objects": {"precioEnvio": 11695.5, "seguroEnvio": 300},
                    },
                ],
            },
        )

    dropi = make(handler)
    quotes = await dropi.quote_shipping(
        "Fusagasugá", "CUNDINAMARCA", [{"id": 1, "price": 44950, "quantity": 2}]
    )
    assert [(q.carrier, q.cost, q.carrier_id) for q in quotes] == [
        ("VELOCES", 9900.0, 6),
        ("ENVIA", 11995.5, 2),
    ]
    await dropi.quote_shipping(
        "Fusagasugá", "Cundinamarca", [{"id": 1, "price": 44950, "quantity": 2}]
    )
    assert calls.count("/department") == 1  # the DANE code is cached


async def test_quote_unknown_city_has_no_coverage():
    def handler(req):
        if req.url.path.endswith("/department"):
            return httpx.Response(200, json={"objects": [{"id": 25, "name": "Cundinamarca"}]})
        return httpx.Response(200, json={"objects": []})

    quotes = await make(handler).quote_shipping(
        "Nowhere", "Cundinamarca", [{"id": 1, "price": 1, "quantity": 1}]
    )
    assert quotes == []


async def test_quote_unreadable_response_raises_instead_of_blocking_orders():
    def handler(req):
        if req.url.path.endswith("/department"):
            return httpx.Response(200, json={"objects": [{"id": 25, "name": "Cundinamarca"}]})
        if req.url.path.endswith("/trajectory/bycity"):
            return httpx.Response(200, json={"objects": [{"name": "FUSAGASUGA", "cod_dane": "1"}]})
        return httpx.Response(200, json={"objects": [{"algo": "raro"}]})

    with pytest.raises(DropiError, match="cotización"):
        await make(handler).quote_shipping(
            "Fusagasugá", "Cundinamarca", [{"id": 1, "price": 1, "quantity": 1}]
        )


async def test_quote_needs_sender_dane():
    settings = Settings(dropi_integration_key="K")
    dropi = HttpDropi(
        settings, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    )
    with pytest.raises(DropiError, match="DANE de origen"):
        await dropi.quote_shipping("x", "y", [])


def test_get_dropi_is_disabled_without_key(monkeypatch):
    from app.config import get_settings
    from app.services import dropi

    monkeypatch.setattr(dropi, "_http", None)
    get_settings.cache_clear()
    monkeypatch.delenv("DROPI_INTEGRATION_KEY", raising=False)
    assert dropi.get_dropi().configured is False


async def test_origin_dane_is_per_product_with_fallback():
    handler = lambda r: httpx.Response(200)  # noqa: E731
    dropi = make(handler, dropi_origin_danes='{"7": "76001000"}')
    assert dropi._origin_dane([{"id": 7}]) == "76001000"
    assert dropi._origin_dane([{"id": 8}]) == "17001000"  # falls back to DROPI_SENDER_DANE
    assert dropi._origin_dane([{"id": 8}, {"id": 7}]) == "76001000"


async def test_generate_guide_puts_the_status():
    seen = {}

    def handler(req):
        seen["method"], seen["path"] = req.method, req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"isSuccess": True, "objects": {"status": "GUIA_GENERADA"}})

    assert await make(handler).generate_guide("55") == "GUIA_GENERADA"
    assert (seen["method"], seen["path"]) == ("PUT", "/integrations/orders/myorders/55")
    assert seen["body"] == {"status": "GUIA_GENERADA"}
