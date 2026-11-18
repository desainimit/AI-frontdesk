"""A patient booked by another patient (a child, a parent), reached through that
patient's phone: the caller books for them and the appointment is in their name.

Revision ID: 0024_patient_contact
Revises: 0023_visit_type
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_patient_contact"
down_revision: str | None = "0023_visit_type"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("patients", sa.Column("contact_patient_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_patients_contact",
        "patients",
        "patients",
        ["tenant_id", "contact_patient_id"],
        ["tenant_id", "id"],
    )
    op.create_index(
        op.f("ix_patients_contact_patient_id"), "patients", ["contact_patient_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_patients_contact_patient_id"), table_name="patients")
    op.drop_constraint("fk_patients_contact", "patients", type_="foreignkey")
    op.drop_column("patients", "contact_patient_id")
