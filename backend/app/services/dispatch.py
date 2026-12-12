"""Build the Dropi order request for a confirmed order.

Why: keeps the mapping Shopify order -> Dropi payload in one pure function.
Invariants:
- Returns a reason string instead of a request when the order cannot be built (product
  without Dropi equivalent, missing surname); the worker turns it into an exception.
- Creating the order is done by worker.dispatch_confirmed, never here.
Tests: tests/test_risk_dispatch.py, tests/test_dispatch_mcp.py
"""

from app.config import Settings
from app.models import Order
from app.services.dropi import DropiOrderRequest
from app.services.risk import _national, dropi_products, variation_problem


def build_request(
    order: Order, settings: Settings, carrier_id: int | None = None
) -> DropiOrderRequest | str:
    """The Dropi order, or the reason it cannot be built."""
    products = dropi_products(order, settings)
    if products is None:
        return "producto sin equivalente en Dropi"
    if problem := variation_problem(order, settings):
        return problem
    parts = order.customer_name.split()
    if len(parts) < 2:
        return "falta el apellido"
    address = order.address1 + (f", {order.address2}" if order.address2 else "")
    return DropiOrderRequest(
        name=parts[0],
        surname=" ".join(parts[1:]),
        phone=_national(order.phone),
        address=address,
        department=order.department,
        city=order.city,
        products=products,
        shop_order_id=str(order.shopify_id),
        shop_order_number=order.shopify_name,
        carrier_id=carrier_id,
        total_order=int(order.total or 0),
    )
