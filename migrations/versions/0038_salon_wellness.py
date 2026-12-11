"""Extend workspace industries and add service catalog details."""

import sqlalchemy as sa
from alembic import op

revision = "0038_salon_wellness"
down_revision = "0037_business_type"
branch_labels = None
depends_on = None

_LEGACY = "'clinic', 'med_spa'"
_SALON = "'hair_salon', 'beauty_salon', 'nail_salon', 'massage_spa', 'wellness_center'"


def _replace_industry_constraint(values: str) -> None:
    name = op.f("ck_tenant_settings_business_type_allowed")
    op.drop_constraint(name, "tenant_settings")
    op.create_check_constraint(
        name,
        "tenant_settings",
        "NOT (document ? 'business_type') OR (jsonb_typeof(document->'business_type') "
        f"= 'string' AND document->>'business_type' IN ({values}))",
    )


def upgrade() -> None:
    _replace_industry_constraint(f"{_LEGACY}, {_SALON}")
    op.add_column(
        "services", sa.Column("category", sa.String(100), server_default="", nullable=False)
    )
    op.add_column(
        "services", sa.Column("price_display", sa.String(100), server_default="", nullable=False)
    )
    op.add_column(
        "services", sa.Column("buffer_minutes", sa.Integer(), server_default="0", nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_services_buffer_range"),
        "services",
        "buffer_minutes BETWEEN 0 AND 120 AND buffer_minutes % 5 = 0",
    )


def downgrade() -> None:
    # Validating the old constraint first prevents a downgrade from rewriting tenant industries.
    _replace_industry_constraint(_LEGACY)
    op.drop_constraint(op.f("ck_services_buffer_range"), "services")
    op.drop_column("services", "buffer_minutes")
    op.drop_column("services", "price_display")
    op.drop_column("services", "category")
