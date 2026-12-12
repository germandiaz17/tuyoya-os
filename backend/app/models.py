"""Core data model: orders, events, messages, settings, the board, stock and ad spend.

Why: the panel shows the full history of an order and the system is audited from it.
Invariants:
- Every change to an order is appended to `order_events`; events are not edited or deleted.
- `OrderStatus` has 16 values; delivered, returned and test orders are final: Dropi
  updates do not move them (see shipments.apply_shipment).
- Test orders (R12) carry `is_test` and never reach Dropi.
Tests: tests/test_shipments.py, tests/test_shopify_webhook.py
"""

import enum
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

JsonType = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> datetime:
    return datetime.now(UTC)


def _values(enum_cls: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_cls]


class OrderStatus(enum.StrEnum):
    RECEIVED = "received"  # just ingested from Shopify
    VALIDATED = "validated"  # passed rules R1/R2/R5, ready for WhatsApp confirmation
    NEEDS_INFO = "needs_info"  # waiting for missing data from the customer (R2, R5)
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # WhatsApp confirmation sent
    CONFIRMED = "confirmed"  # customer confirmed; pending dispatch in Dropi
    AWAITING_GUIDE = "awaiting_guide"  # confirmed in Dropi, waiting for the guide
    DISPATCHED = "dispatched"  # created/confirmed in Dropi
    IN_TRANSIT = "in_transit"
    AT_OFFICE = "at_office"  # waiting for pickup at the carrier office
    INCIDENT = "incident"  # novedad
    DELIVERED = "delivered"
    RETURNING = "returning"  # the carrier is sending it back; not final
    RETURNED = "returned"
    CANCELLED = "cancelled"
    EXCEPTION = "exception"  # needs a human decision
    TEST = "test"  # test order, never sent to Dropi (R12)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    shopify_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    shopify_name: Mapped[str] = mapped_column(String(32))  # e.g. "#1087"
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus, native_enum=False, length=32, values_callable=_values),
        default=OrderStatus.RECEIVED,
        index=True,
    )
    status_reason: Mapped[str | None] = mapped_column(String(255))  # rule id / human note

    customer_name: Mapped[str] = mapped_column(String(255), default="")
    phone: Mapped[str | None] = mapped_column(String(20), index=True)  # E.164, e.g. +573001234567
    department: Mapped[str] = mapped_column(String(120), default="")
    city: Mapped[str] = mapped_column(String(120), default="")
    address1: Mapped[str] = mapped_column(String(255), default="")
    address2: Mapped[str] = mapped_column(String(255), default="")

    quantity: Mapped[int] = mapped_column(Integer, default=1)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(3), default="COP")
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)

    dropi_order_id: Mapped[str | None] = mapped_column(String(32), index=True)
    tracking_code: Mapped[str | None] = mapped_column(String(64))
    carrier: Mapped[str | None] = mapped_column(String(64))
    dropi_status: Mapped[str | None] = mapped_column(String(64))  # last Dropi text, normalized

    raw: Mapped[dict] = mapped_column(JsonType, default=dict)  # last Shopify payload
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    events: Mapped[list["OrderEvent"]] = relationship(
        back_populates="order", order_by="OrderEvent.id", cascade="all, delete-orphan"
    )
    messages: Mapped[list["Message"]] = relationship(
        back_populates="order", order_by="Message.id", cascade="all, delete-orphan"
    )

    @property
    def traffic_info(self) -> Any:
        """Traffic light (events must be loaded; a None level when unknown)."""
        from app.services.traffic import Traffic, traffic_light

        if "events" in sa_inspect(self).unloaded:
            return Traffic(None)
        return traffic_light(self)

    @property
    def traffic(self) -> str | None:
        return self.traffic_info.level

    @property
    def traffic_reason(self) -> str:
        return self.traffic_info.reason

    @property
    def margin(self) -> int | None:
        return self.traffic_info.margin

    @property
    def expected_profit(self) -> int | None:
        return self.traffic_info.expected_profit

    @property
    def carrier_choice(self) -> dict[str, Any] | None:
        """The last `carrier_choice` event (why this carrier); None when none was recorded or
        the events are not loaded."""
        if "events" in sa_inspect(self).unloaded:
            return None
        found = [e for e in self.events if e.type == "carrier_choice"]
        return dict(found[-1].data) if found else None

    @property
    def novelty_action(self) -> dict[str, Any] | None:
        """Next step for an incident (None unless INCIDENT with events loaded)."""
        if self.status != OrderStatus.INCIDENT or "events" in sa_inspect(self).unloaded:
            return None
        from app.services.novelty import novelty_action

        return novelty_action(self)

    @property
    def products(self) -> list[dict[str, Any]]:
        """Line items from the last Shopify payload: [{"title": ..., "quantity": ...}]."""
        items = (self.raw or {}).get("line_items") or []
        return [
            {"title": str(i.get("title") or ""), "quantity": int(i.get("quantity") or 1)}
            for i in items
            if isinstance(i, dict)
        ]


class OrderEvent(Base):
    __tablename__ = "order_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(64))  # e.g. "ingested", "status_changed"
    source: Mapped[str] = mapped_column(String(32))  # shopify | system | whatsapp | dropi | owner
    data: Mapped[dict] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    order: Mapped[Order] = relationship(back_populates="events")


class MessageDirection(enum.StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), index=True
    )
    phone: Mapped[str] = mapped_column(String(20), index=True)
    direction: Mapped[MessageDirection] = mapped_column(
        Enum(MessageDirection, native_enum=False, length=16, values_callable=_values)
    )
    template: Mapped[str | None] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text, default="")
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)  # WhatsApp wamid
    status: Mapped[str] = mapped_column(String(32), default="queued")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # inbound only

    order: Mapped[Order | None] = relationship(back_populates="messages")


class WebhookReceipt(Base):
    """One row per webhook delivery, so retries from Shopify/Meta are processed only once."""

    __tablename__ = "webhook_receipts"
    __table_args__ = (UniqueConstraint("source", "delivery_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    delivery_id: Mapped[str] = mapped_column(String(128))
    topic: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Setting(Base):
    """Editable business configuration (rules, thresholds, blocked zones, kit prices)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JsonType)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PushSubscription(Base):
    """A browser/phone that asked to receive panel notifications (Web Push)."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(600), unique=True)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- TuyoYa AI: shared work board for the owner and the agents -------------------------


class TaskStatus(enum.StrEnum):
    TODO = "todo"  # por hacer
    DOING = "doing"  # en curso
    REVIEW = "review"  # para aprobar (waiting for Germán)
    DONE = "done"  # hecho
    REJECTED = "rejected"  # rechazado: back to the agent with a comment


class Product(Base):
    """A product the company works on (research, launch, campaigns)."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    stage: Mapped[str] = mapped_column(String(40), default="idea")
    dropi_product_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    shopify_handle: Mapped[str] = mapped_column(String(200), default="")
    vault_path: Mapped[str] = mapped_column(String(300), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Task(Base):
    """A card on the board. Agents and the owner create, move and comment on them."""

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    department: Mapped[str] = mapped_column(String(40), default="")
    assignee: Mapped[str] = mapped_column(String(60), default="")
    status: Mapped[TaskStatus] = mapped_column(
        Enum(TaskStatus, name="task_status", values_callable=_values),
        default=TaskStatus.TODO,
        index=True,
    )
    gate: Mapped[int] = mapped_column(Integer, default=0)  # 0 none, 1 product, 2 creative, 3 budget
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    deliverable: Mapped[str] = mapped_column(Text, default="")  # vault path, URL or short result
    due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product | None] = relationship(lazy="selectin")
    comments: Mapped[list["TaskComment"]] = relationship(
        back_populates="task", order_by="TaskComment.id", cascade="all, delete-orphan"
    )


class TaskComment(Base):
    __tablename__ = "task_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    author: Mapped[str] = mapped_column(String(60))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="comments")


class StockSnapshot(Base):
    """The supplier's stock of one Dropi product (or one of its variations) at a given time.

    `variation_id` is null for the product total. Read by `app.services.stock`.
    """

    __tablename__ = "stock_snapshots"
    __table_args__ = (
        Index("ix_stock_snapshots_product_taken", "dropi_product_id", "variation_id", "taken_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_key: Mapped[str] = mapped_column(String(60))  # keyword of DROPI_PRODUCT_MAP
    dropi_product_id: Mapped[int] = mapped_column(BigInteger)
    variation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    stock: Mapped[int] = mapped_column(Integer)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdSpendDaily(Base):
    """Meta ad insights of one campaign on one day (Bogotá date), in COP and counts.

    One row per (day, campaign_id); the sync upserts the last days because Meta revises them.
    Read by `app.services.metrics`. Reach summed across days over-counts (it is approximate).
    """

    __tablename__ = "ad_spend_daily"
    __table_args__ = (
        UniqueConstraint("day", "campaign_id", name="uq_ad_spend_daily_day_campaign"),
        Index("ix_ad_spend_daily_day", "day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    campaign_id: Mapped[str] = mapped_column(String(40))
    campaign_name: Mapped[str] = mapped_column(String(200), default="")
    spend: Mapped[int] = mapped_column(Integer, default=0)  # COP
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    reach: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    link_clicks: Mapped[int] = mapped_column(Integer, default=0)
    landing_views: Mapped[int] = mapped_column(Integer, default=0)
    checkouts: Mapped[int] = mapped_column(Integer, default=0)
    meta_purchases: Mapped[int] = mapped_column(Integer, default=0)
    meta_purchase_value: Mapped[int] = mapped_column(Integer, default=0)  # COP
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CarrierOutcome(Base):
    """What happened to one Dropi order, per carrier: the history the carrier study reads.

    One row per Dropi order (`dropi_order_id`, upserted by `sync_carrier_history`). `carrier` and
    `city` are normalized (see `app.services.carriers`); `department` is null until a TuyOS order
    or another order of the same city tells it. `status_bucket` is delivered | returned |
    in_flight | cancelled | other. `source` is "dropi" (Dropi's list) or "tuyos" (our order only).
    """

    __tablename__ = "carrier_outcomes"
    __table_args__ = (
        Index("ix_carrier_outcomes_carrier", "carrier"),
        Index("ix_carrier_outcomes_created", "created_at"),
    )

    dropi_order_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    carrier: Mapped[str] = mapped_column(String(64))
    city: Mapped[str] = mapped_column(String(120), default="")
    department: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status_bucket: Mapped[str] = mapped_column(String(16), default="other")
    dropi_status: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    had_novelty: Mapped[bool] = mapped_column(Boolean, default=False)
    went_to_office: Mapped[bool] = mapped_column(Boolean, default=False)
    freight: Mapped[int | None] = mapped_column(Integer, nullable=True)  # COP
    source: Mapped[str] = mapped_column(String(8), default="dropi")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
