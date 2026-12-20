"""Tenant-owned Stripe checkout and prepaid visit balances."""

import sqlalchemy as sa
from alembic import op

revision = "0041_session_purchases"
down_revision = "0040_linked_bookings"
branch_labels = None
depends_on = None


def purposes(include_payments: bool) -> None:
    values = "'telephony','stt','tts','llm','embeddings'"
    if include_payments:
        values += ",'payments'"
    name = op.f("ck_tenant_integrations_purpose_allowed")
    op.drop_constraint(name, "tenant_integrations", type_="check")
    op.create_check_constraint(name, "tenant_integrations", f"purpose IN ({values})")


def upgrade() -> None:
    purposes(True)
    op.create_table(
        "session_purchases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("patient_id", sa.Uuid(), nullable=False),
        sa.Column("service_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("price_id", sa.String(110), nullable=False),
        sa.Column("checkout_id", sa.String(255)),
        sa.Column("credits", sa.Integer(), nullable=False),
        sa.Column("remaining", sa.Integer(), nullable=False),
        sa.Column("debit_no_show", sa.Boolean(), nullable=False),
        sa.Column("valid_days", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "id", name="uq_session_purchases_tenant_id_id"),
        sa.UniqueConstraint("tenant_id", "checkout_id", name="uq_session_purchases_checkout"),
        sa.ForeignKeyConstraint(["tenant_id", "patient_id"], ["patients.tenant_id", "patients.id"]),
        sa.ForeignKeyConstraint(["tenant_id", "service_id"], ["services.tenant_id", "services.id"]),
        sa.CheckConstraint(
            "credits BETWEEN 1 AND 500 AND remaining BETWEEN 0 AND credits", name="credits"
        ),
        sa.CheckConstraint(
            "status IN ('pending','paid','expired','blocked','paused')", name="status"
        ),
    )
    op.create_index("ix_session_purchases_tenant_id", "session_purchases", ["tenant_id"])
    op.create_index(
        "ix_pending_purchase",
        "session_purchases",
        ["tenant_id", "patient_id", "price_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.execute("ALTER TABLE session_purchases ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE session_purchases FORCE ROW LEVEL SECURITY")
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    op.execute(
        f"CREATE POLICY tenant_isolation ON session_purchases USING ({scope}) WITH CHECK ({scope})"
    )
    op.add_column("appointments", sa.Column("purchase_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_appointments_purchase",
        "appointments",
        "session_purchases",
        ["tenant_id", "purchase_id"],
        ["tenant_id", "id"],
    )


def downgrade() -> None:
    purposes(False)
    op.drop_constraint("fk_appointments_purchase", "appointments", type_="foreignkey")
    op.drop_column("appointments", "purchase_id")
    op.drop_table("session_purchases")
