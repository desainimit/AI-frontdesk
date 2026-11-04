"""What each call used of paid services, and the rupee rate costs are shown with.

Revision ID: 0017_call_usage
Revises: 0016_message_delivery
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_call_usage"
down_revision: str | None = "0016_message_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PLATFORM_ADMIN = (
    "EXISTS (SELECT 1 FROM accounts a WHERE a.id = "
    "NULLIF(current_setting('app.platform_user_id', true), '')::uuid "
    "AND a.is_active AND a.is_platform_admin)"
)


def upgrade() -> None:
    op.create_table(
        "call_usage",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("call_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("service", sa.String(length=60), nullable=False),
        sa.Column("units", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("cost", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("currency", sa.String(length=3), server_default="USD", nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('recognition', 'voice', 'phone')", name=op.f("ck_call_usage_kind_allowed")
        ),
        sa.CheckConstraint(
            "currency IN ('USD', 'INR')", name=op.f("ck_call_usage_currency_allowed")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_usage")),
    )
    op.create_index("ix_call_usage_call", "call_usage", ["call_id"], unique=False)
    op.create_index(
        "ix_call_usage_tenant_created", "call_usage", ["tenant_id", "created_at"], unique=False
    )
    op.execute("ALTER TABLE call_usage ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE call_usage FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON call_usage "
        f"USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})"
    )
    # Numbers only; administrators read them across clinics, like the model's usage.
    op.execute(f"CREATE POLICY platform_health ON call_usage FOR SELECT USING ({PLATFORM_ADMIN})")

    # Sarvam bills in rupees; usage is shown in dollars at the administrators' rate.
    op.add_column(
        "platform_settings",
        sa.Column(
            "rupees_per_dollar",
            sa.Numeric(precision=10, scale=4),
            server_default="94.64",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_platform_settings_rupees_per_dollar_range"),
        "platform_settings",
        "rupees_per_dollar > 0 AND rupees_per_dollar <= 1000",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_platform_settings_rupees_per_dollar_range"), "platform_settings", type_="check"
    )
    op.drop_column("platform_settings", "rupees_per_dollar")
    op.drop_table("call_usage")
