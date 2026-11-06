"""Feature flags: a feature on for every clinic, or only for chosen ones.

Keys are fixed in app/platform/flags.py and seeded here, all off. A clinic reads only
its own rows; a platform administrator manages them all.

Revision ID: 0020_feature_flags
Revises: 0019_platform_calls
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_feature_flags"
down_revision: str | None = "0019_platform_calls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PLATFORM_ADMIN = (
    "EXISTS (SELECT 1 FROM accounts a WHERE a.id = "
    "NULLIF(current_setting('app.platform_user_id', true), '')::uuid "
    "AND a.is_active AND a.is_platform_admin)"
)
KEYS = ("web_chat", "whatsapp", "flow_builder")


def upgrade() -> None:
    op.create_table(
        "feature_flags",
        sa.Column("key", sa.String(length=40), nullable=False),
        sa.Column("everyone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_feature_flags")),
    )
    op.create_table(
        "feature_flag_clinics",
        sa.Column("key", sa.String(length=40), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["key"], ["feature_flags.key"], name=op.f("fk_feature_flag_clinics_key_feature_flags")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_feature_flag_clinics_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("key", "tenant_id", name=op.f("pk_feature_flag_clinics")),
    )
    op.create_index(
        op.f("ix_feature_flag_clinics_tenant_id"), "feature_flag_clinics", ["tenant_id"]
    )
    op.execute("ALTER TABLE feature_flag_clinics ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE feature_flag_clinics FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON feature_flag_clinics FOR SELECT "
        f"USING (tenant_id = {TENANT})"
    )
    op.execute(
        f"CREATE POLICY platform_flags ON feature_flag_clinics "
        f"USING ({PLATFORM_ADMIN}) WITH CHECK ({PLATFORM_ADMIN})"
    )
    flags = sa.table("feature_flags", sa.column("key", sa.String()))
    op.bulk_insert(flags, [{"key": key} for key in KEYS])


def downgrade() -> None:
    op.drop_table("feature_flag_clinics")
    op.drop_table("feature_flags")
