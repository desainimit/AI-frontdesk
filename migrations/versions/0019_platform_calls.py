"""Call details across clinics for platform administrators, without any words.

`platform_calls` is the only way in: when a call came and ended, how, the last three
digits of the caller's number, and the structured post-call outcome. The summary,
transcript and turns are not in it, and the API login gets no new rights on the
tables themselves. The policies below apply only to the view's owner, so the view can
read across clinics while the API login still sees one clinic at a time.

Revision ID: 0019_platform_calls
Revises: 0018_platform_reads
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019_platform_calls"
down_revision: str | None = "0018_platform_reads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLATFORM_ADMIN = (
    "EXISTS (SELECT 1 FROM accounts a WHERE a.id = "
    "NULLIF(current_setting('app.platform_user_id', true), '')::uuid "
    "AND a.is_active AND a.is_platform_admin)"
)


def upgrade() -> None:
    for table in ("calls", "post_call_reports"):
        op.execute(
            f"CREATE POLICY platform_calls ON {table} FOR SELECT TO CURRENT_USER "
            f"USING ({PLATFORM_ADMIN})"
        )
    op.execute(
        f"""
        CREATE VIEW platform_calls WITH (security_barrier = true) AS
        SELECT c.id, c.tenant_id, c.status, c.created_at, c.started_at, c.ended_at,
               c.end_reason, right(c.caller_number, 3) AS caller_tail,
               r.outcome ->> 'resolution' AS resolution,
               r.outcome ->> 'safety_decision' AS safety_decision,
               r.outcome ->> 'follow_up' AS follow_up
        FROM calls c
        LEFT JOIN post_call_reports r ON r.tenant_id = c.tenant_id AND r.call_id = c.id
        WHERE {PLATFORM_ADMIN}
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW platform_calls")
    for table in ("calls", "post_call_reports"):
        op.execute(f"DROP POLICY platform_calls ON {table}")
