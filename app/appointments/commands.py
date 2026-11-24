from datetime import UTC, datetime, timedelta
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
    expected_version: int = Field(ge=1)


class RepeatAppointment(BaseModel):
    """Book the same visit again every few weeks, at the same time of day."""

    model_config = ConfigDict(extra="forbid")
    every_weeks: int = Field(ge=1, le=8)
    # Visits in all, this one included.
    times: int = Field(ge=2, le=12)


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
