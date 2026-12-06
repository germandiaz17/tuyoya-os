from decimal import Decimal

from app.config import Settings
from app.models import Order
from app.services.dropi_mcp import _order_line, _quote_line
from app.services.risk import dropi_products


def _order(items, total):
    return Order(shopify_id=1, shopify_name="#1136", customer_name="Juan Carlos Quintero",
                 total=Decimal(str(total)), raw={"line_items": items})


def test_polo_uses_sku_as_variation_and_matches_paid_total():
    order = _order([{"title": "Polo Piqué Clásico Hombre – Regalo de Navidad", "sku": "2413845",
                     "price": "89900.00", "quantity": 2}], 119908.62)
    products = dropi_products(order, Settings())
    assert products == [{"id": 2293984, "price": 59954, "quantity": 2,
                         "variation_id": 2413845}]


def test_simple_product_keeps_price_and_no_variation():
    order = _order([{"title": "Crema Candela 300 ml", "sku": "", "price": "74900",
                     "quantity": 1}], 74900)
    assert dropi_products(order, Settings()) == [{"id": 2106565, "price": 74900, "quantity": 1}]


def test_unknown_product_is_none():
    order = _order([{"title": "Reloj", "sku": "", "price": "50000", "quantity": 1}], 50000)
    assert dropi_products(order, Settings()) is None


def test_mcp_lines_carry_variation():
    p = {"id": 2293984, "price": 59954, "quantity": 2, "variation_id": 2413845}
    assert _quote_line(p) == {"id": 2293984, "type": "VARIABLE", "quantity": 2, "price": 59954,
                              "variation_id": 2413845}
    assert _order_line(p) == {"id": 2293984, "price": 59954, "quantity": 2,
                              "variation_id": 2413845}
    assert _quote_line({"id": 1, "price": 10, "quantity": 1})["type"] == "SIMPLE"


def test_numeric_sku_on_non_variable_product_is_not_a_variation():
    # Order #1137: Candela with an internal numeric SKU must quote as SIMPLE.
    order = _order([{"title": "Crema Candela 300 ml – Cuidado para piel", "sku": "5467457457",
                     "price": "74900.0", "quantity": 1}], 74900)
    assert dropi_products(order, Settings()) == [{"id": 2106565, "price": 74900, "quantity": 1}]
