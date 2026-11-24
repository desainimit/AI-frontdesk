from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.domain import TenantRecord


class Appointment(TenantRecord):
    __tablename__ = "appointments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_appointments_tenant_id_id"),
        UniqueConstraint("tenant_id", "number", name="uq_appointments_number"),
        ForeignKeyConstraint(["tenant_id", "provider_id"], ["providers.tenant_id", "providers.id"]),
        ForeignKeyConstraint(["tenant_id", "patient_id"], ["patients.tenant_id", "patients.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "service_id"],
            ["services.tenant_id", "services.id"],
            name="fk_appointments_service",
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
            (text("tstzrange(starts_at, ends_at, '[)')"), "&&"),
            where=text("status = 'booked'"),
            name="ex_appointments_provider_overlap",
            using="gist",
        ),
        ExcludeConstraint(
            ("tenant_id", "="),
            ("patient_id", "="),
            (text("tstzrange(starts_at, ends_at, '[)')"), "&&"),
            where=text("status = 'booked'"),
            name="ex_appointments_patient_overlap",
            using="gist",
        ),
        Index(
            "ix_appointments_series",
            "tenant_id",
            "series_id",
            postgresql_where=text("series_id IS NOT NULL"),
        ),
    )
    provider_id: Mapped[UUID]
    patient_id: Mapped[UUID]
    # The appointment type; empty for a booking made without one.
    service_id: Mapped[UUID | None]
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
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
