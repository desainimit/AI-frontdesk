"""Platform administrators read memberships and every clinic's activity log.

Read only: the policies below allow SELECT and nothing else, so administrators still
change a clinic only through a support visit. Transcripts and call contents stay
behind the tenant policy. The API login's new column rights are in provision.py.

A trigger also keeps the API login from switching off a platform administrator's
account, which its new right to lock accounts would otherwise allow.

Revision ID: 0018_platform_reads
Revises: 0017_call_usage
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018_platform_reads"
down_revision: str | None = "0017_call_usage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLATFORM_ADMIN = (
    "EXISTS (SELECT 1 FROM accounts a WHERE a.id = "
    "NULLIF(current_setting('app.platform_user_id', true), '')::uuid "
    "AND a.is_active AND a.is_platform_admin)"
)
TABLES = ("users", "tenant_roles", "audit_events")


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"CREATE POLICY platform_read ON {table} FOR SELECT USING ({PLATFORM_ADMIN})"
        )
    op.execute(
        """
        CREATE FUNCTION protect_platform_admins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF OLD.is_platform_admin AND NEW.is_active IS DISTINCT FROM OLD.is_active
             AND current_user <> (SELECT tableowner FROM pg_tables
                                  WHERE schemaname = 'public' AND tablename = 'accounts') THEN
            RAISE EXCEPTION 'platform administrator accounts are changed by the setup job only'
              USING ERRCODE = '42501';
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER accounts_protect_platform_admins BEFORE UPDATE OF is_active ON accounts "
        "FOR EACH ROW EXECUTE FUNCTION protect_platform_admins()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER accounts_protect_platform_admins ON accounts")
    op.execute("DROP FUNCTION protect_platform_admins()")
    for table in TABLES:
        op.execute(f"DROP POLICY platform_read ON {table}")
