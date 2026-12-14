"""Validate workspace industry while allowing legacy settings without a discriminator."""

from alembic import op

revision = "0037_business_type"
down_revision = "0036_whatsapp"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE tenant_settings ADD CONSTRAINT ck_tenant_settings_business_type_allowed
        CHECK (NOT (document ? 'business_type') OR
               (jsonb_typeof(document->'business_type') = 'string' AND
                document->>'business_type' IN ('clinic', 'med_spa'))) NOT VALID
    """)
    op.execute(
        "ALTER TABLE tenant_settings VALIDATE CONSTRAINT ck_tenant_settings_business_type_allowed"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_tenant_settings_business_type_allowed"), "tenant_settings")
