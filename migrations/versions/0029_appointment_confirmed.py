"""The patient confirmed they are coming, by replying to their reminder.

Revision ID: 0029_appointment_confirmed
Revises: 0028_appointment_outcome
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029_appointment_confirmed"
down_revision: str | None = "0028_appointment_outcome"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("confirmed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("appointments", "confirmed_at")
