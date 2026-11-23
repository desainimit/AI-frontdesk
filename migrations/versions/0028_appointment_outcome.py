"""What happened to an appointment: the patient arrived, was seen, or did not come.

appointments.status may now also be 'completed' (seen) or 'no_show'. arrived_at: when
the front desk marked them in (the appointment stays 'booked' meanwhile, so its time
stays taken). outcome_at: when it was marked seen or not come.

Revision ID: 0028_appointment_outcome
Revises: 0027_knowledge_search
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028_appointment_outcome"
down_revision: str | None = "0027_knowledge_search"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_appointments_status_allowed"), "appointments", type_="check")
    op.create_check_constraint(
        op.f("ck_appointments_status_allowed"),
        "appointments",
        "status IN ('booked', 'cancelled', 'completed', 'no_show')",
    )
    op.add_column("appointments", sa.Column("arrived_at", sa.DateTime(timezone=True)))
    op.add_column("appointments", sa.Column("outcome_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("appointments", "outcome_at")
    op.drop_column("appointments", "arrived_at")
    op.execute("UPDATE appointments SET status = 'booked' WHERE status IN ('completed', 'no_show')")
    op.drop_constraint(op.f("ck_appointments_status_allowed"), "appointments", type_="check")
    op.create_check_constraint(
        op.f("ck_appointments_status_allowed"), "appointments", "status IN ('booked', 'cancelled')"
    )
