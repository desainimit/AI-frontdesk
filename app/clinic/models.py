from datetime import date, time
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Integer,
    String,
    Time,
    UniqueConstraint,
    Uuid,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.domain import TenantRecord


class Service(TenantRecord):
    """An appointment type, such as "New patient visit". Its length sets the slot size."""

    __tablename__ = "services"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_services_tenant_id_id"),
        UniqueConstraint("tenant_id", "name", name="uq_services_name"),
        CheckConstraint("duration_minutes BETWEEN 5 AND 240", name="duration_range"),
        CheckConstraint(
            "buffer_minutes BETWEEN 0 AND 120 AND buffer_minutes % 5 = 0", name="buffer_range"
        ),
        CheckConstraint(
            "recall_after_days IS NULL OR recall_after_days BETWEEN 7 AND 730",
            name="recall_range",
        ),
    )
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    duration_minutes: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(100), default="", server_default="")
    price_display: Mapped[str] = mapped_column(String(100), default="", server_default="")
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Patients seen for this are texted to come back after this many days.
    recall_after_days: Mapped[int | None] = mapped_column(Integer, default=None)
    # The doctors who do it; empty is every doctor.
    provider_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(Uuid()), default=list, server_default=text("'{}'::uuid[]")
    )

    def public_details(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ("category", self.category),
                ("price", self.price_display),
            )
            if value
        }


class ProviderSchedule(TenantRecord):
    """One working window in a provider's week, in the clock time of their location."""

    __tablename__ = "provider_schedules"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "provider_id"],
            ["providers.tenant_id", "providers.id"],
            name="fk_provider_schedules_provider",
        ),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        CheckConstraint("starts < ends", name="ordered_window"),
    )
    provider_id: Mapped[UUID]
    weekday: Mapped[int]  # 0 is Monday
    starts: Mapped[time] = mapped_column(Time(timezone=False))
    ends: Mapped[time] = mapped_column(Time(timezone=False))


class ProviderTimeOff(TenantRecord):
    """Whole days a provider is away. Both ends are included."""

    __tablename__ = "provider_time_off"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "provider_id"],
            ["providers.tenant_id", "providers.id"],
            name="fk_provider_time_off_provider",
        ),
        CheckConstraint("ends_on >= starts_on", name="ordered_days"),
    )
    provider_id: Mapped[UUID]
    starts_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(200), default="", server_default="")
