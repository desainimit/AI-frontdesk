from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.domain import TenantRecord


class SessionPurchase(TenantRecord):
    """The terms are frozen when checkout starts, even if the business edits its plan."""

    __tablename__ = "session_purchases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_session_purchases_tenant_id_id"),
        UniqueConstraint("tenant_id", "checkout_id", name="uq_session_purchases_checkout"),
        CheckConstraint(
            "refund_amount IS NULL OR (kind='deposit' AND paid_amount IS NOT NULL "
            "AND refund_amount > 0 AND refund_amount < paid_amount)",
            name="partial_deposit",
        ),
        UniqueConstraint("tenant_id", "charge_id", name="uq_purchase_charge_id"),
        UniqueConstraint("tenant_id", "subscription_id", name="uq_purchase_subscription_id"),
        ForeignKeyConstraint(
            ["tenant_id", "deposit_for"],
            ["appointments.tenant_id", "appointments.id"],
            name="fk_purchase_deposit",
            use_alter=True,
        ),
        CheckConstraint(
            "kind IN ('package','deposit','membership') AND rollover_limit BETWEEN 0 AND 500 "
            "AND (kind = 'deposit') = (deposit_for IS NOT NULL)",
            name="terms",
        ),
        Index(
            "ix_active_deposit",
            "tenant_id",
            "deposit_for",
            unique=True,
            postgresql_where=text(
                "deposit_for IS NOT NULL AND status NOT IN ('expired','refunded')"
            ),
        ),
        Index(
            "ix_active_membership",
            "tenant_id",
            "patient_id",
            "price_id",
            unique=True,
            postgresql_where=text("kind = 'membership' AND status NOT IN ('expired','ended')"),
        ),
        ForeignKeyConstraint(["tenant_id", "patient_id"], ["patients.tenant_id", "patients.id"]),
        ForeignKeyConstraint(["tenant_id", "service_id"], ["services.tenant_id", "services.id"]),
        CheckConstraint(
            "credits BETWEEN 1 AND 500 AND remaining BETWEEN 0 AND credits + rollover_limit",
            name="credits",
        ),
        CheckConstraint(
            "status IN ('pending','paid','expired','blocked','paused',"
            "'refunding','refunded','past_due','ended')",
            name="status",
        ),
        Index(
            "ix_pending_purchase",
            "tenant_id",
            "patient_id",
            "price_id",
            unique=True,
            postgresql_where=text("status = 'pending' AND deposit_for IS NULL"),
        ),
    )
    patient_id: Mapped[UUID]
    service_id: Mapped[UUID]
    name: Mapped[str] = mapped_column(String(80))
    price_id: Mapped[str] = mapped_column(String(110))
    checkout_id: Mapped[str | None] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(12), server_default="package")
    additional_services: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid()), server_default="{}")
    allow_promotions: Mapped[bool] = mapped_column(server_default=false())
    allow_refunds: Mapped[bool] = mapped_column(server_default=false())
    rollover_limit: Mapped[int] = mapped_column(server_default="0")
    cancel_at_end: Mapped[bool] = mapped_column(server_default=false())
    deposit_for: Mapped[UUID | None]
    subscription_id: Mapped[str | None] = mapped_column(String(255))
    charge_id: Mapped[str | None] = mapped_column(String(255))
    invoice_id: Mapped[str | None] = mapped_column(String(255))
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_amount: Mapped[int | None]
    currency: Mapped[str | None] = mapped_column(String(3))
    refund_amount: Mapped[int | None]
    refund_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credits: Mapped[int]
    remaining: Mapped[int]
    debit_no_show: Mapped[bool]
    valid_days: Mapped[int]
    status: Mapped[str] = mapped_column(String(12))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Appointment(TenantRecord):
    __tablename__ = "appointments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_appointments_tenant_id_id"),
        UniqueConstraint("tenant_id", "number", name="uq_appointments_number"),
        ForeignKeyConstraint(
            ["tenant_id", "purchase_id"],
            ["session_purchases.tenant_id", "session_purchases.id"],
            name="fk_appointments_purchase",
        ),
        ForeignKeyConstraint(["tenant_id", "provider_id"], ["providers.tenant_id", "providers.id"]),
        ForeignKeyConstraint(["tenant_id", "patient_id"], ["patients.tenant_id", "patients.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "service_id"],
            ["services.tenant_id", "services.id"],
            name="fk_appointments_service",
        ),
        CheckConstraint(
            "service_ends_at > starts_at AND service_ends_at <= ends_at", name="service_duration"
        ),
        CheckConstraint("ends_at > starts_at", name="positive_duration"),
        CheckConstraint(
            "status IN ('booked', 'cancelled', 'completed', 'no_show')", name="status_allowed"
        ),
        CheckConstraint("version >= 1", name="positive_version"),
        CheckConstraint(
            "feedback_score IS NULL OR feedback_score BETWEEN 1 AND 5", name="feedback_range"
        ),
        CheckConstraint(
            "visit_type IS NULL OR visit_type IN ('new_patient', 'follow_up', 'other')",
            name="visit_type_choice",
        ),
        ExcludeConstraint(
            ("tenant_id", "="),
            ("provider_id", "="),
            (text("coalesce(class_id, id)"), "<>"),
            (text("tstzrange(starts_at, ends_at, '[)')"), "&&"),
            where=text("status = 'booked'"),
            name="ex_appointments_distinct_sessions",
            using="gist",
        ),
        ExcludeConstraint(
            ("tenant_id", "="),
            ("patient_id", "="),
            (text("tstzrange(starts_at, coalesce(service_ends_at, ends_at), '[)')"), "&&"),
            where=text("status = 'booked'"),
            name="ex_appointments_patient_overlap",
            using="gist",
        ),
        Index(
            "ix_appointments_group",
            "tenant_id",
            "group_id",
            postgresql_where=text("group_id IS NOT NULL"),
        ),
        Index(
            "ix_appointments_series",
            "tenant_id",
            "series_id",
            postgresql_where=text("series_id IS NOT NULL"),
        ),
    )
    debit_invoice: Mapped[str | None] = mapped_column(String(255))
    purchase_id: Mapped[UUID | None]
    class_id: Mapped[UUID | None]
    group_id: Mapped[UUID | None]
    provider_id: Mapped[UUID]
    patient_id: Mapped[UUID]
    # The appointment type; empty for a booking made without one.
    service_id: Mapped[UUID | None]
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    service_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="booked")
    version: Mapped[int] = mapped_column(Integer, default=1)
    # What patients and staff quote: shown as A-1042 (see `reference`).
    number: Mapped[int] = mapped_column(Integer)
    # A first visit, a follow-up or something else, and why, in a few words: what the
    # team needs before the patient arrives. Empty for bookings made without them.
    visit_type: Mapped[str | None] = mapped_column(String(20), default=None)
    reason: Mapped[str | None] = mapped_column(String(200), default=None)
    # The front desk marked them in; the appointment stays booked, its time taken.
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # The patient replied to their reminder that they are coming.
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # When it was marked seen ('completed') or not come ('no_show').
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Booked as a repeat: the first appointment's id, on it and on each repeat.
    series_id: Mapped[UUID | None] = mapped_column(default=None)
    # The patient's 1-5 answer to the after-visit text, and when it came.
    feedback_score: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class AppointmentCounter(Base):
    """The last appointment number each clinic gave out."""

    __tablename__ = "appointment_counters"
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    last: Mapped[int] = mapped_column(Integer)


def reference(number: int) -> str:
    """An appointment number as patients and staff see it."""
    return f"A-{number}"
