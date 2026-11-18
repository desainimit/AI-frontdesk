"""Usage that matches the bill: who paid, the provider's own price, every kind of use.

call_usage now also keeps texts, number rental and document search, says whose account
paid (the platform's or the clinic's own) and whether a cost is the provider's own
figure. ai_turns says whose model account paid. Past texts are copied in from the
delivery log, and past call legs are queued to have Twilio's price read.

Revision ID: 0025_usage_accuracy
Revises: 0024_patient_contact
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025_usage_accuracy"
down_revision: str | None = "0024_patient_contact"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Twilio's US/Canada price per text segment and its usual carrier fee (prices.py).
_SEGMENT_USD = 0.0083 + 0.0042


def upgrade() -> None:
    op.add_column(
        "ai_turns",
        sa.Column("paid_by", sa.String(length=8), server_default="platform", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_ai_turns_paid_by_allowed"), "ai_turns", "paid_by IN ('platform', 'clinic')"
    )

    op.alter_column("call_usage", "call_id", existing_type=sa.Uuid(), nullable=True)
    # One document search costs a fraction of a millionth of a dollar.
    op.alter_column(
        "call_usage",
        "cost",
        existing_type=sa.Numeric(precision=14, scale=6),
        type_=sa.Numeric(precision=18, scale=10),
    )
    for column in (
        sa.Column("paid_by", sa.String(length=8), server_default="platform", nullable=False),
        sa.Column("source", sa.String(length=10), server_default="measured", nullable=False),
        sa.Column("ref", sa.String(length=60), nullable=True),
        sa.Column("check_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checks", sa.SmallInteger(), server_default="0", nullable=False),
    ):
        op.add_column("call_usage", column)
    op.drop_constraint(op.f("ck_call_usage_kind_allowed"), "call_usage", type_="check")
    op.create_check_constraint(
        op.f("ck_call_usage_kind_allowed"),
        "call_usage",
        "kind IN ('recognition', 'voice', 'phone', 'text', 'number', 'embeddings')",
    )
    op.drop_constraint(op.f("ck_call_usage_currency_allowed"), "call_usage", type_="check")
    op.create_check_constraint(
        op.f("ck_call_usage_currency_allowed"), "call_usage", "currency ~ '^[A-Z]{3}$'"
    )
    op.create_check_constraint(
        op.f("ck_call_usage_paid_by_allowed"), "call_usage", "paid_by IN ('platform', 'clinic')"
    )
    op.create_check_constraint(
        op.f("ck_call_usage_source_allowed"),
        "call_usage",
        "source IN ('measured', 'estimate', 'provider')",
    )
    op.create_index(
        "uq_call_usage_ref",
        "call_usage",
        ["tenant_id", "kind", "ref"],
        unique=True,
        postgresql_where=sa.text("ref IS NOT NULL"),
    )
    op.create_index(
        "ix_call_usage_check_after",
        "call_usage",
        ["check_after"],
        postgresql_where=sa.text("check_after IS NOT NULL"),
    )

    # A call on a clinic's own Twilio account was paid by the clinic.
    op.execute(
        "UPDATE call_usage u SET paid_by = 'clinic' FROM calls c "
        "WHERE u.call_id = c.id AND u.kind = 'phone' AND c.integration_id IS NOT NULL"
    )
    # Each call's line: Twilio's own price is read for it from now on.
    op.execute(
        "UPDATE call_usage u SET ref = c.provider_call_id, source = 'estimate', "
        "check_after = now() FROM calls c "
        "WHERE u.call_id = c.id AND u.kind = 'phone' AND u.service <> 'twilio:stream'"
    )

    # Texts were priced from the delivery log; they are kept here now, like every use.
    # Segments as app/platform/prices.py counts them: 160 plain characters (153 when
    # split), 70 with any other (67). A body whose bytes equal its characters is plain.
    op.execute(
        "INSERT INTO call_usage (id, tenant_id, kind, service, units, cost, currency, "
        "source, ref, check_after, created_at) "
        "SELECT gen_random_uuid(), tenant_id, 'text', "
        "CASE WHEN recipient LIKE '+1%' THEN 'twilio:sms:out' ELSE 'twilio:sms:out:other' END, "
        "segments, CASE WHEN recipient LIKE '+1%' THEN round(segments * "
        f"{_SEGMENT_USD}, 6) END, 'USD', 'estimate', provider_message_id, "
        "CASE WHEN provider_message_id IS NOT NULL THEN sent_at END, sent_at "
        "FROM (SELECT *, CASE "
        "WHEN octet_length(body) = char_length(body) THEN "
        "CASE WHEN char_length(body) <= 160 THEN 1 ELSE ceil(char_length(body) / 153.0) END "
        "ELSE CASE WHEN char_length(body) <= 70 THEN 1 ELSE ceil(char_length(body) / 67.0) END "
        "END AS segments FROM outbound_messages "
        "WHERE channel = 'sms' AND status = 'sent' AND sent_at IS NOT NULL) AS sent "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM call_usage WHERE kind NOT IN ('recognition', 'voice', 'phone')")
    op.execute("DELETE FROM call_usage WHERE call_id IS NULL")
    op.drop_index("ix_call_usage_check_after", table_name="call_usage")
    op.drop_index("uq_call_usage_ref", table_name="call_usage")
    op.drop_constraint(op.f("ck_call_usage_source_allowed"), "call_usage", type_="check")
    op.drop_constraint(op.f("ck_call_usage_paid_by_allowed"), "call_usage", type_="check")
    op.drop_constraint(op.f("ck_call_usage_currency_allowed"), "call_usage", type_="check")
    op.execute(
        "UPDATE call_usage SET cost = NULL, currency = 'USD' WHERE currency NOT IN ('USD', 'INR')"
    )
    op.create_check_constraint(
        op.f("ck_call_usage_currency_allowed"), "call_usage", "currency IN ('USD', 'INR')"
    )
    op.drop_constraint(op.f("ck_call_usage_kind_allowed"), "call_usage", type_="check")
    op.create_check_constraint(
        op.f("ck_call_usage_kind_allowed"),
        "call_usage",
        "kind IN ('recognition', 'voice', 'phone')",
    )
    for column in ("checks", "check_after", "ref", "source", "paid_by"):
        op.drop_column("call_usage", column)
    op.alter_column("call_usage", "call_id", existing_type=sa.Uuid(), nullable=False)
    op.alter_column(
        "call_usage",
        "cost",
        existing_type=sa.Numeric(precision=18, scale=10),
        type_=sa.Numeric(precision=14, scale=6),
    )
    op.drop_constraint(op.f("ck_ai_turns_paid_by_allowed"), "ai_turns", type_="check")
    op.drop_column("ai_turns", "paid_by")
