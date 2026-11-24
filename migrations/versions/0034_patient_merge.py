"""Merging duplicate patients.

patients.merged_into_id: a duplicate whose visits, calls, texts and tickets were moved
to another patient. It stays on file for the record and drops out of lists and of
matching callers by their number.

Revision ID: 0034_patient_merge
Revises: 0033_appointment_series
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034_patient_merge"
down_revision: str | None = "0033_appointment_series"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("patients", sa.Column("merged_into_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_patients_merged_into",
        "patients",
        "patients",
        ["tenant_id", "merged_into_id"],
        ["tenant_id", "id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_patients_merged_into", "patients", type_="foreignkey")
    op.drop_column("patients", "merged_into_id")
