from datetime import date
from uuid import UUID

from sqlalchemy import Boolean, Date, ForeignKeyConstraint, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.domain import TenantRecord


class Patient(TenantRecord):
    __tablename__ = "patients"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_patients_tenant_id_id"),
        UniqueConstraint("tenant_id", "account_identifier", name="uq_patients_account_identifier"),
        ForeignKeyConstraint(
            ["tenant_id", "contact_patient_id"],
            ["patients.tenant_id", "patients.id"],
            name="fk_patients_contact",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "merged_into_id"],
            ["patients.tenant_id", "patients.id"],
            name="fk_patients_merged_into",
        ),
    )
    display_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(16))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    account_identifier: Mapped[str | None] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(254))
    # Preferred language for messages, as a code such as "en" or "hi".
    language: Mapped[str | None] = mapped_column(String(10))
    # The patient asked not to receive text messages.
    sms_opt_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Someone booked by another patient (a child, a parent) and reached through that
    # patient's phone. A number identifies only the patient who is nobody's family member.
    contact_patient_id: Mapped[UUID | None] = mapped_column(default=None, index=True)
    # A duplicate merged into another patient: kept for the record, out of lists and
    # of matching callers by their number.
    merged_into_id: Mapped[UUID | None] = mapped_column(default=None)
