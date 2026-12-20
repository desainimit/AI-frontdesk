from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, computed_field

from app.appointments.models import reference


class Slot(BaseModel):
    starts_at: datetime
    ends_at: datetime
    service_ends_at: datetime | None = None


class AppointmentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    tenant_id: UUID
    provider_id: UUID
    patient_id: UUID
    service_id: UUID | None = None
    starts_at: datetime
    ends_at: datetime
    service_ends_at: datetime | None = None
    status: Literal["booked", "cancelled", "completed", "no_show"]
    version: int
    number: int
    visit_type: Literal["new_patient", "follow_up", "other"] | None = None
    reason: str | None = None
    arrived_at: datetime | None = None
    outcome_at: datetime | None = None
    confirmed_at: datetime | None = None
    series_id: UUID | None = None
    class_id: UUID | None = None
    group_id: UUID | None = None
    purchase_id: UUID | None = None
    feedback_score: int | None = None
    feedback_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # Display labels for lists. The patient name is present only for callers who may
    # read patients; an appointment reader without that permission gets None.
    provider_name: str | None = None
    patient_name: str | None = None
    service_name: str | None = None
    # Who booked a family member in (a son for his mother), with the patient name.
    booked_by_name: str | None = None

    @computed_field
    @property
    def reference(self) -> str:
        """The appointment number as patients and staff quote it: A-1042."""
        return reference(self.number)


class LinkedResult(BaseModel):
    group_id: UUID
    booked: list[AppointmentView]


class ChangedVisits(BaseModel):
    visits: list[AppointmentView]


class RepeatResult(BaseModel):
    """The repeats booked, and the times that were taken and left out."""

    booked: list[AppointmentView]
    skipped: list[datetime]
