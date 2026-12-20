"""Freeze checkout terms, bind deposits and track renewable benefits."""

import sqlalchemy as sa
from alembic import op

revision = "0043_memberships"
down_revision = "0042_class_offers"
branch_labels = None
depends_on = None

TABLE = "session_purchases"
OLD = "'pending','paid','expired','blocked','paused'"
NEW = OLD + ",'refunding','refunded','past_due','ended'"
FIELDS = (
    sa.Column("kind", sa.String(12), server_default="package", nullable=False),
    sa.Column("additional_services", sa.ARRAY(sa.Uuid()), server_default="{}", nullable=False),
    sa.Column("allow_promotions", sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column("allow_refunds", sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column("rollover_limit", sa.Integer(), server_default="0", nullable=False),
    sa.Column("cancel_at_end", sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column("deposit_for", sa.Uuid()),
    sa.Column("subscription_id", sa.String(255)),
    sa.Column("charge_id", sa.String(255)),
    sa.Column("invoice_id", sa.String(255)),
    sa.Column("period_start", sa.DateTime(timezone=True)),
    sa.Column("refund_requested_at", sa.DateTime(timezone=True)),
)


def checks(extended: bool) -> None:
    for key, rule in {
        "credits": "credits BETWEEN 1 AND 500 AND remaining BETWEEN 0 AND credits"
        + (" + rollover_limit" if extended else ""),
        "status": f"status IN ({NEW if extended else OLD})",
    }.items():
        name = op.f(f"ck_session_purchases_{key}")
        op.drop_constraint(name, TABLE, type_="check")
        op.create_check_constraint(name, TABLE, rule)


def upgrade() -> None:
    for column in FIELDS:
        op.add_column(TABLE, column)
    op.add_column("appointments", sa.Column("debit_invoice", sa.String(255)))
    checks(True)
    op.create_check_constraint(
        "terms",
        TABLE,
        "kind IN ('package','deposit','membership') AND rollover_limit BETWEEN 0 AND 500 "
        "AND (kind = 'deposit') = (deposit_for IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_purchase_deposit",
        TABLE,
        "appointments",
        ["tenant_id", "deposit_for"],
        ["tenant_id", "id"],
    )
    for key in ("charge_id", "subscription_id"):
        op.create_unique_constraint("uq_purchase_" + key, TABLE, ["tenant_id", key])
    op.create_index(
        "ix_active_deposit",
        TABLE,
        ["tenant_id", "deposit_for"],
        unique=True,
        postgresql_where=sa.text(
            "deposit_for IS NOT NULL AND status NOT IN ('expired','refunded')"
        ),
    )
    op.create_index(
        "ix_active_membership",
        TABLE,
        ["tenant_id", "patient_id", "price_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'membership' AND status NOT IN ('expired','ended')"),
    )
    op.drop_index("ix_pending_purchase", table_name=TABLE)
    op.create_index(
        "ix_pending_purchase",
        TABLE,
        ["tenant_id", "patient_id", "price_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND deposit_for IS NULL"),
    )


def downgrade() -> None:
    checks(False)
    op.drop_index("ix_pending_purchase", table_name=TABLE)
    op.create_index(
        "ix_pending_purchase",
        TABLE,
        ["tenant_id", "patient_id", "price_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    for index in ("ix_active_deposit", "ix_active_membership"):
        op.drop_index(index, table_name=TABLE)
    op.drop_constraint(op.f("ck_session_purchases_terms"), TABLE, type_="check")
    op.drop_constraint("fk_purchase_deposit", TABLE, type_="foreignkey")
    for key in ("charge_id", "subscription_id"):
        op.drop_constraint("uq_purchase_" + key, TABLE, type_="unique")
    op.drop_column("appointments", "debit_invoice")
    for column in reversed(FIELDS):
        op.drop_column(TABLE, column.name)
