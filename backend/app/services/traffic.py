"""Traffic light of an order: green, yellow or red.

Why: the owner wants to see at a glance which orders ship on their own (green), which need the
assistant or a human (yellow) and which are not worth shipping (red), and to filter by it.
Invariants:
- A pure function of the order and its events: nothing is stored, so it can never drift.
- Every customer is written to whatever the colour; the colour only decides the dispatch.
- Red means the risk rules say "do not ship" (R3, R4, R6, R7, no coverage). Yellow is anything
  that does not go straight through. Green is a clean pass.
- None = not assessed yet (the order has not reached the risk rules).
Tests: tests/test_traffic.py
"""

from dataclasses import dataclass

from app.models import Order, OrderStatus

RED_RULES = ("R3", "R4", "R6", "R7")
# These statuses always need somebody, whatever the risk rules said.
NEEDS_HUMAN = (OrderStatus.NEEDS_INFO, OrderStatus.INCIDENT, OrderStatus.EXCEPTION)


@dataclass(frozen=True, slots=True)
class Traffic:
    level: str | None  # "green" | "yellow" | "red" | None
    reason: str = ""
    margin: int | None = None  # profit if delivered, COP
    expected_profit: int | None = None  # profit weighted by the buyer's odds, COP


def _last_assessment(order: Order) -> dict | None:
    for event in reversed(order.events):
        if event.type == "risk_assessed":
            return event.data or {}
    return None


def _owner_released(order: Order) -> bool:
    """An owner or agent action after the last assessment releases a red/yellow hold."""
    seen = False
    for event in order.events:
        if event.type == "risk_assessed":
            seen = False
        elif event.type in ("owner_action", "agent_action"):
            seen = True
    return seen


def _level_of(data: dict) -> str:
    """Level of an assessment, also for events recorded before `level` existed."""
    level = data.get("level")
    if level in ("green", "yellow", "red"):
        return level
    reason = str(data.get("reason") or "")
    if data.get("ok") is False:
        return "red" if reason.startswith(RED_RULES) else "yellow"
    return "yellow" if data.get("warning") else "green"


def traffic_light(order: Order) -> Traffic:
    """The traffic light of an order (events must be loaded)."""
    data = _last_assessment(order)
    profit = (data or {}).get("profit") or {}
    margin = profit.get("margin")
    expected = profit.get("expected_profit")
    if data is None:
        if order.status == OrderStatus.NEEDS_INFO:
            return Traffic("yellow", order.status_reason or "faltan datos del cliente")
        return Traffic(None)
    level = _level_of(data)
    reason = str(data.get("reason") or data.get("note") or data.get("warning") or "")
    if level == "green" and order.status in NEEDS_HUMAN:
        level, reason = "yellow", order.status_reason or "requiere revisión"
    if level == "green":
        reason = "cumple todos los criterios"
    return Traffic(level, reason, margin, expected)
