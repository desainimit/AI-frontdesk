"""Recall: an appointment type can ask patients back after some days.

services.recall_after_days: after a visit of this type is marked seen, the patient is
texted that many days later that it is time for their next one (unless they booked).

Revision ID: 0031_service_recall
Revises: 0030_waitlist
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031_service_recall"
down_revision: str | None = "0030_waitlist"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("services", sa.Column("recall_after_days", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_services_recall_range"),
        "services",
        "recall_after_days IS NULL OR recall_after_days BETWEEN 7 AND 730",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_services_recall_range"), "services", type_="check")
    op.drop_column("services", "recall_after_days")
