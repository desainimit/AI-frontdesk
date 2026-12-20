"""Keep existing lines, calls and pending messages on Twilio."""

import sqlalchemy as sa
from alembic import op

revision = "0039_telnyx"
down_revision = "0038_salon_wellness"
branch_labels = None
depends_on = None

TABLES = ("phone_numbers", "calls", "outbound_messages")
WIDTHS = (
    ("calls", "provider_call_id", 34, 255),
    ("calls", "stream_sid", 34, 64),
    ("call_usage", "ref", 60, 255),
)


def _checks(*, telnyx: bool) -> None:
    purposes = "'telephony', 'stt', 'tts', 'llm', 'email', 'google_calendar', 'microsoft_calendar'"
    slot = "slot = 'primary'"
    sid = "provider_number_sid IS NULL OR provider_number_sid ~ '^PN[0-9a-fA-F]{32}$'"
    if telnyx:
        purposes += ", 'telephony_telnyx'"
        slot = (
            "(slot = 'primary' AND provider <> 'telnyx') OR "
            "(purpose = 'telephony' AND slot = 'telnyx' AND provider = 'telnyx')"
        )
        sid = (
            "provider_number_sid IS NULL OR "
            "(telephony_provider = 'twilio' AND provider_number_sid ~ '^PN[0-9a-fA-F]{32}$') OR "
            "(telephony_provider = 'telnyx' AND provider_number_sid ~ '^[0-9]{1,20}$')"
        )
    for table, suffix, clause in (
        ("tenant_integrations", "slot_allowed", slot),
        ("platform_connections", "purpose_allowed", f"purpose IN ({purposes})"),
        ("phone_numbers", "provider_number_sid", sid),
    ):
        name = op.f(f"ck_{table}_{suffix}")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, clause)


def upgrade() -> None:
    for table in TABLES:
        op.add_column(
            table,
            sa.Column("telephony_provider", sa.String(10), nullable=False, server_default="twilio"),
        )
        op.create_check_constraint(
            op.f(f"ck_{table}_telephony_provider_allowed"),
            table,
            "telephony_provider IN ('twilio', 'telnyx')",
        )
    op.add_column("outbound_messages", sa.Column("integration_id", sa.UUID()))
    for table, column, _, width in WIDTHS:
        op.alter_column(table, column, type_=sa.String(width))
    _checks(telnyx=True)


def downgrade() -> None:
    # Never relabel Telnyx history as Twilio or truncate an external reference.
    for table in TABLES:
        if op.get_bind().scalar(
            sa.text(f"SELECT 1 FROM {table} WHERE telephony_provider = 'telnyx' LIMIT 1")
        ):
            raise RuntimeError("Telnyx data prevents a safe downgrade")
    _checks(telnyx=False)
    for table, column, width, _ in WIDTHS:
        op.alter_column(table, column, type_=sa.String(width))
    op.drop_column("outbound_messages", "integration_id")
    for table in TABLES:
        op.drop_column(table, "telephony_provider")
