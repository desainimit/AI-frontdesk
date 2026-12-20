"""Persist verified charge totals and bind a partial deposit refund to its first attempt."""

import sqlalchemy as sa
from alembic import op

revision = "0047_deposit_refund"
down_revision = "0046_package_rights"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session_purchases", sa.Column("paid_amount", sa.Integer()))
    op.add_column("session_purchases", sa.Column("currency", sa.String(3)))
    op.add_column("session_purchases", sa.Column("refund_amount", sa.Integer()))
    op.create_check_constraint(
        "partial_deposit",
        "session_purchases",
        "refund_amount IS NULL OR (kind='deposit' AND paid_amount IS NOT NULL "
        "AND refund_amount > 0 AND refund_amount < paid_amount)",
    )


def downgrade() -> None:
    op.execute("""
        ALTER TABLE session_purchases ADD CONSTRAINT no_partial_refunds
        CHECK (refund_amount IS NULL)
    """)
    for name in ("refund_amount", "currency", "paid_amount"):
        op.drop_column("session_purchases", name)
