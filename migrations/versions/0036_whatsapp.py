"""WhatsApp: a text thread can run over WhatsApp as well as SMS.

conversations.via: how the patient last wrote (sms or whatsapp), and
conversations.whatsapp_until: until when WhatsApp lets the clinic answer freely (24
hours after their last WhatsApp message). outbound_messages.via: how a text goes out.

Revision ID: 0036_whatsapp
Revises: 0035_visit_feedback
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036_whatsapp"
down_revision: str | None = "0035_visit_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("conversations", "outbound_messages"):
        op.add_column(
            table,
            sa.Column("via", sa.String(10), nullable=False, server_default="sms"),
        )
        op.create_check_constraint(
            op.f(f"ck_{table}_via_allowed"), table, "via IN ('sms', 'whatsapp')"
        )
    op.add_column(
        "conversations", sa.Column("whatsapp_until", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("conversations", "whatsapp_until")
    for table in ("conversations", "outbound_messages"):
        op.drop_constraint(op.f(f"ck_{table}_via_allowed"), table, type_="check")
        op.drop_column(table, "via")
