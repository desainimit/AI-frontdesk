from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


class TimeCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    starts_at: AwareDatetime

    @field_validator("starts_at")
    @classmethod
    def utc_start(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class TimeWindow(TimeCommand):
    ends_at: AwareDatetime

    @field_validator("ends_at")
    @classmethod
    def utc_end(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class SlotQuery(TimeWindow):
    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.ends_at - self.starts_at > timedelta(days=31):
            raise ValueError("Query at most 31 days of availability")
        return self


class SlotRequest(SlotQuery):
    """The query string of a slot search."""

    patient_id: UUID | None = None
    moving_id: UUID | None = None
    # The appointment type; it sets how long each slot is.
    service_id: UUID | None = None


# A first visit, a follow-up of an earlier one, or something else (a test, a vaccine).
VisitType = Literal["new_patient", "follow_up", "other"]


class BookAppointment(TimeCommand):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "starts_at": "2026-10-01T09:00:00+05:30",
                "provider_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                "patient_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
            }
        },
    )
    provider_id: UUID
    patient_id: UUID
    # The appointment type. It sets how long the appointment lasts.
    service_id: UUID | None = None
    visit_type: VisitType | None = None
    reason: str | None = Field(default=None, max_length=200)


class LinkedBooking(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visits: list[BookAppointment] = Field(min_length=2, max_length=12)


class RescheduleAppointment(TimeCommand):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "starts_at": "2026-10-01T10:00:00+05:30",
                "expected_version": 1,
            }
        },
    )
    expected_version: int = Field(ge=1, examples=[1])


class CancelAppointment(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "expected_version": 1,
            }
        },
    )
    expected_version: int = Field(ge=1, examples=[1])


class RecordVisit(BaseModel):
    """What the front desk saw: the patient arrived, was seen, or did not come; `booked`
    takes back a mark made by mistake."""

    model_config = ConfigDict(extra="forbid")
    outcome: Literal["arrived", "completed", "no_show", "booked"]
    purchase_id: UUID | None = None
    expected_version: int = Field(ge=1)


class RepeatAppointment(BaseModel):
    """Repeat at the same local time, anchoring short months to their last day."""

    model_config = ConfigDict(extra="forbid")
    every_weeks: int = Field(default=1, ge=1, le=8)
    every_months: int | None = Field(default=None, ge=1, le=12)
    every_days: int | None = Field(default=None, ge=1, le=365)
    skip_dates: list[date] = Field(default_factory=list[date], max_length=52)

    @model_validator(mode="after")
    def one_interval(self) -> Self:
        intervals = {"every_days", "every_weeks", "every_months"} & self.model_fields_set
        if sum(getattr(self, key) is not None for key in intervals) > 1:
            raise ValueError("Choose a single repeat interval")
        return self

    def occurrence(self, anchor: datetime, step: int) -> datetime:
        if not self.every_months:
            return anchor + timedelta(days=step * (self.every_days or self.every_weeks * 7))
        years, offset = divmod(anchor.month - 1 + step * self.every_months, 12)
        year, month = anchor.year + years, offset + 1
        return anchor.replace(
            year=year, month=month, day=min(anchor.day, monthrange(year, month)[1])
        )

    # Visits in all, this one included.
    times: int = Field(ge=2, le=52)


RelatedScope = Literal["group", "series", "class"]


class RelatedChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: RelatedScope
    versions: dict[UUID, int] = Field(min_length=1, max_length=52)
    action: Literal["cancel", "shift"]
    offset_minutes: int | None = Field(default=None, ge=-525600, le=525600, multiple_of=5)

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.action == "shift" and not self.offset_minutes:
            raise ValueError("Set a nonzero time change")
        if self.action == "cancel" and self.offset_minutes is not None:
            raise ValueError("Do not move cancelled visits")
        if any(version < 1 for version in self.versions.values()):
            raise ValueError("Invalid visit version")
        return self


class CancelSeries(BaseModel):
    """Cancel this visit and the later ones booked with it."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)


class WalkIn(BaseModel):
    """Someone at the desk without an appointment: the doctor's next free time today,
    marked arrived."""

    model_config = ConfigDict(extra="forbid")
    patient_id: UUID
    provider_id: UUID
    service_id: UUID | None = None
