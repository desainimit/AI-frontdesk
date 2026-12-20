"""Link individual reservations and pin waitlist offer expiry at issuance."""

import sqlalchemy as sa
from alembic import op

revision = "0040_linked_bookings"
down_revision = "0039_telnyx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("group_id", sa.Uuid(), nullable=True))
    op.create_index(
        "ix_appointments_group",
        "appointments",
        ["tenant_id", "group_id"],
        postgresql_where=sa.text("group_id IS NOT NULL"),
    )
    op.add_column(
        "waitlist_entries", sa.Column("offer_expires_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("waitlist_entries", "offer_expires_at")
    op.drop_index("ix_appointments_group", table_name="appointments")
    op.drop_column("appointments", "group_id")
