"""Which doctors do an appointment type.

services.provider_ids: the doctors who do it; empty means every doctor. A booking
with anyone else is refused, and the receptionist is told who does what.

Revision ID: 0032_service_doctors
Revises: 0031_service_recall
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032_service_doctors"
down_revision: str | None = "0031_service_recall"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "provider_ids",
            postgresql.ARRAY(sa.Uuid()),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
    )


def downgrade() -> None:
    op.drop_column("services", "provider_ids")
