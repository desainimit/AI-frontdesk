"""After-visit feedback: the patient's 1-5 answer to "how was your visit?".

appointments.feedback_score and feedback_at, set from their reply to the feedback text.

Revision ID: 0035_visit_feedback
Revises: 0034_patient_merge
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035_visit_feedback"
down_revision: str | None = "0034_patient_merge"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("feedback_score", sa.SmallInteger(), nullable=True))
    op.add_column(
        "appointments", sa.Column("feedback_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_appointments_feedback_range"),
        "appointments",
        "feedback_score IS NULL OR feedback_score BETWEEN 1 AND 5",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_appointments_feedback_range"), "appointments", type_="check")
    op.drop_column("appointments", "feedback_at")
    op.drop_column("appointments", "feedback_score")
