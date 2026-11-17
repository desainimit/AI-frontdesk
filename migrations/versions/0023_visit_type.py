"""What kind of visit an appointment is (a first visit, a follow-up, something else) and
the reason in the patient's own few words, so the team sees why they are coming.

Revision ID: 0023_visit_type
Revises: 0022_announcements_support
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023_visit_type"
down_revision: str | None = "0022_announcements_support"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("visit_type", sa.String(length=20), nullable=True))
    op.add_column("appointments", sa.Column("reason", sa.String(length=200), nullable=True))
    op.create_check_constraint(
        op.f("ck_appointments_visit_type_choice"),
        "appointments",
        "visit_type IS NULL OR visit_type IN ('new_patient', 'follow_up', 'other')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_appointments_visit_type_choice"), "appointments", type_="check")
    op.drop_column("appointments", "reason")
    op.drop_column("appointments", "visit_type")
