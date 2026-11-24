from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CreatePatient(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "display_name": "Jane Doe",
                "phone": "+919876543210",
            }
        },
    )
    display_name: str = Field(min_length=1, max_length=200, examples=["Jane Doe"])
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$", max_length=16, examples=["+919876543210"])
    date_of_birth: date | None = None
    account_identifier: str | None = Field(
        default=None, min_length=4, max_length=64, pattern=r"^[A-Za-z0-9._-]+$"
    )
    email: str | None = Field(default=None, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}(-Latn)?$")
    sms_opt_out: bool = False


class UpdatePatient(BaseModel):
    """Contact details. Verification factors have their own write-only route."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=200)
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$", max_length=16)
    email: str | None = Field(default=None, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}(-Latn)?$")
    sms_opt_out: bool = False


class PatientView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    tenant_id: UUID
    display_name: str
    phone: str
    email: str | None
    language: str | None
    sms_opt_out: bool
    created_at: datetime
    # A family member booked by another patient and reached through that patient's phone:
    # who that is. Empty for everyone else.
    contact_patient_id: UUID | None = None
    contact_name: str | None = None
    # Merged into this patient; it has their visits now.
    merged_into_id: UUID | None = None


class UpdatePatientVerification(BaseModel):
    """Administrative factors are write-only; neither appears in patient views."""

    model_config = ConfigDict(extra="forbid", strict=True)
    date_of_birth: date | None = None
    account_identifier: str | None = Field(
        default=None, min_length=4, max_length=64, pattern=r"^[A-Za-z0-9._-]+$"
    )


class MergePatients(BaseModel):
    """Move everything of `duplicate_id` onto this patient; the duplicate is set aside."""

    model_config = ConfigDict(extra="forbid")
    duplicate_id: UUID


class LikelyDuplicate(BaseModel):
    """Two patients who are probably one person."""

    patients: list[PatientView]
    # same_phone: the same number and a matching name; same_birth: the same name and
    # date of birth on different numbers.
    reason: Literal["same_phone", "same_birth"]
