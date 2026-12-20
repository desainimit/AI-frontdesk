"""Staff ranking is opt-in. Existing entries remain tied at zero."""

import sqlalchemy as sa
from alembic import op

revision = "0044_waitlist_priority"
down_revision = "0043_memberships"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "waitlist_entries", sa.Column("priority", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_check_constraint("priority_range", "waitlist_entries", "priority BETWEEN 0 AND 100")
    op.create_index(
        "ix_waitlist_offer_history",
        "outbound_messages",
        ["tenant_id", "appointment_id", "recipient"],
        postgresql_where=sa.text("kind = 'waitlist_offer'"),
    )


def downgrade() -> None:
    op.drop_index("ix_waitlist_offer_history", table_name="outbound_messages")
    op.drop_constraint(
        op.f("ck_waitlist_entries_priority_range"), "waitlist_entries", type_="check"
    )
    op.drop_column("waitlist_entries", "priority")
