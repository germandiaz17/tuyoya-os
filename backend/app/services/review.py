"""Run the validation rules on an order and move it to validated / needs_info / exception."""

from app.config import Settings
from app.models import Order, OrderStatus
from app.services.orders import add_event, set_status
from app.services.validation import OrderFacts, Outcome, missing_fields, validate

REVIEWABLE = (OrderStatus.RECEIVED, OrderStatus.NEEDS_INFO, OrderStatus.EXCEPTION)


def city_unrecognized(order: Order) -> bool:
    """True while the last `city_unrecognized` event (Dropi has no such city) names the order's
    current city and department; fixing the city clears it, so the order revalidates itself."""
    last = next((e.data for e in reversed(order.events) if e.type == "city_unrecognized"), None)
    return bool(last) and (last.get("city"), last.get("department")) == (
        order.city, order.department)


def facts_of(order: Order) -> OrderFacts:
    return OrderFacts(
        customer_name=order.customer_name,
        phone=order.phone,
        department=order.department,
        city=order.city,
        address1=order.address1,
        address2=order.address2,
        city_unrecognized=city_unrecognized(order),
    )


def missing_for(order: Order, settings: Settings) -> list[str]:
    return missing_fields(facts_of(order), settings.require_neighborhood)


def review_order(
    order: Order,
    blocked_keys: list[str],
    source: str = "system",
    require_neighborhood: bool = True,
) -> OrderStatus:
    """Apply R1/R2/R5. Only logs when the outcome actually changes (safe to re-run)."""
    result = validate(facts_of(order), blocked_keys, require_neighborhood)
    if result.outcome == Outcome.EXCEPTION:
        target, reason = OrderStatus.EXCEPTION, result.reason
    elif result.outcome == Outcome.NEEDS_INFO:
        target, reason = OrderStatus.NEEDS_INFO, result.reason
    else:
        target, reason = OrderStatus.VALIDATED, "R1/R2/R5 ok"

    last_missing = next(
        (e.data.get("fields") for e in reversed(order.events) if e.type == "missing_data"), None
    )
    changed = order.status != target or order.status_reason != reason
    if changed:
        set_status(order, target, reason, source)
    if target == OrderStatus.NEEDS_INFO and (changed or last_missing != result.missing):
        add_event(order, "missing_data", source, {"fields": result.missing})
    return target


def review(order: Order, settings: Settings, source: str = "system") -> OrderStatus:
    """review_order with the business settings applied."""
    return review_order(order, settings.blocked_zone_keys, source, settings.require_neighborhood)
