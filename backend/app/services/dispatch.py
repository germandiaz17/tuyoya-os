"""Create the Dropi order for a confirmed order."""

from app.config import Settings
from app.models import Order
from app.services.dropi import DropiOrderRequest
from app.services.risk import _national, dropi_products


def build_request(
    order: Order, settings: Settings, carrier_id: int | None = None
) -> DropiOrderRequest | str:
    """The Dropi order, or the reason it cannot be built."""
    products = dropi_products(order, settings)
    if products is None:
        return "producto sin equivalente en Dropi"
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
