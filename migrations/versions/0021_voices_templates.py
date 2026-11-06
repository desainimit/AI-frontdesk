"""Voices clinics may choose, and named templates a new clinic can start from.

Neither table belongs to a clinic, so neither has row security; only platform
administrator routes write them. An empty `platform_voices` means every voice of the
platform's voice account may be chosen, as before.

Revision ID: 0021_voices_templates
Revises: 0020_feature_flags
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021_voices_templates"
down_revision: str | None = "0020_feature_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "platform_voices",
        sa.Column("voice_id", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("voice_id", name=op.f("pk_platform_voices")),
    )
    op.create_table(
        "clinic_templates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("kind", sa.String(length=40), server_default="", nullable=False),
        sa.Column("defaults", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clinic_templates")),
        sa.UniqueConstraint("name", name=op.f("uq_clinic_templates_name")),
    )


def downgrade() -> None:
    op.drop_table("clinic_templates")
    op.drop_table("platform_voices")
