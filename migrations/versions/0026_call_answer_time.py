"""How quickly each call was answered.

calls.answer_ms: from the call's audio beginning to the first sound the caller heard.
calls.start_timings: the steps in between (setup, recognition ready), in milliseconds.

Revision ID: 0026_call_answer_time
Revises: 0025_usage_accuracy
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0026_call_answer_time"
down_revision: str | None = "0025_usage_accuracy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("calls", sa.Column("answer_ms", sa.Integer(), nullable=True))
    op.add_column(
        "calls",
        sa.Column(
            "start_timings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("calls", "start_timings")
    op.drop_column("calls", "answer_ms")
