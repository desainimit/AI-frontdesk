"""Repeating appointments: the visits booked together share a series.

appointments.series_id: the first appointment's id on it and on every repeat of it.

Revision ID: 0033_appointment_series
Revises: 0032_service_doctors
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033_appointment_series"
down_revision: str | None = "0032_service_doctors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("series_id", sa.Uuid(), nullable=True))
    op.create_index(
        op.f("ix_appointments_series"),
        "appointments",
        ["tenant_id", "series_id"],
        postgresql_where=sa.text("series_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_appointments_series"), table_name="appointments")
    op.drop_column("appointments", "series_id")
