"""Announcements to clinics, and clinic support tickets to the platform team.

Announcements belong to no clinic; which clinics see one is in announcement_clinics,
which a clinic reads for itself only. Support tickets and their messages belong to
the clinic that opened them (tenant policy) and are worked by platform
administrators (platform policy). None of this touches patient tickets.

Revision ID: 0022_announcements_support
Revises: 0021_voices_templates
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0022_announcements_support"
down_revision: str | None = "0021_voices_templates"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PLATFORM_ADMIN = (
    "EXISTS (SELECT 1 FROM accounts a WHERE a.id = "
    "NULLIF(current_setting('app.platform_user_id', true), '')::uuid "
    "AND a.is_active AND a.is_platform_admin)"
)


def _stamps() -> list[sa.Column[Any]]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _secure(table: str, *, tenant_writes: bool) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    if tenant_writes:
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})"
        )
    else:
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} FOR SELECT USING (tenant_id = {TENANT})"
        )
    op.execute(
        f"CREATE POLICY platform_support ON {table} "
        f"USING ({PLATFORM_ADMIN}) WITH CHECK ({PLATFORM_ADMIN})"
    )


def upgrade() -> None:
    op.create_table(
        "announcements",
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("body", sa.String(length=1000), server_default="", nullable=False),
        sa.Column("tone", sa.String(length=10), server_default="info", nullable=False),
        sa.Column("everyone", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        *_stamps(),
        sa.CheckConstraint(
            "tone IN ('info', 'warning')", name=op.f("ck_announcements_tone_allowed")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["accounts.id"], name=op.f("fk_announcements_created_by_accounts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_announcements")),
    )
    op.create_table(
        "announcement_clinics",
        sa.Column("announcement_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name=op.f("fk_announcement_clinics_announcement_id_announcements"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_announcement_clinics_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint(
            "announcement_id", "tenant_id", name=op.f("pk_announcement_clinics")
        ),
    )
    op.create_index(
        op.f("ix_announcement_clinics_tenant_id"), "announcement_clinics", ["tenant_id"]
    )
    _secure("announcement_clinics", tenant_writes=False)
    op.create_table(
        "announcement_dismissals",
        sa.Column("announcement_id", sa.Uuid(), nullable=False),
        sa.Column("viewer_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name=op.f("fk_announcement_dismissals_announcement_id_announcements"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "announcement_id", "viewer_id", name=op.f("pk_announcement_dismissals")
        ),
    )

    op.create_table(
        "support_tickets",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="open", nullable=False),
        sa.Column("priority", sa.String(length=10), server_default="normal", nullable=False),
        sa.Column("opened_by", sa.Uuid(), nullable=False),
        sa.Column("last_reply_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_reply_from", sa.String(length=10), server_default="clinic", nullable=False),
        *_stamps(),
        sa.CheckConstraint(
            "status IN ('open', 'waiting', 'closed')",
            name=op.f("ck_support_tickets_status_allowed"),
        ),
        sa.CheckConstraint(
            "priority IN ('low', 'normal', 'high', 'urgent')",
            name=op.f("ck_support_tickets_priority_allowed"),
        ),
        sa.CheckConstraint(
            "last_reply_from IN ('clinic', 'platform')",
            name=op.f("ck_support_tickets_reply_from_allowed"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_support_tickets_tenant_id_tenants")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "opened_by"],
            ["users.tenant_id", "users.id"],
            name="fk_support_tickets_opener",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_support_tickets")),
        sa.UniqueConstraint("tenant_id", "id", name="uq_support_tickets_tenant_id"),
    )
    op.create_index(op.f("ix_support_tickets_tenant_id"), "support_tickets", ["tenant_id"])
    op.create_index("ix_support_tickets_queue", "support_tickets", ["status", "last_reply_at"])
    _secure("support_tickets", tenant_writes=True)

    op.create_table(
        "support_messages",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("ticket_id", sa.Uuid(), nullable=False),
        sa.Column("author_user_id", sa.Uuid(), nullable=True),
        sa.Column("author_account_id", sa.Uuid(), nullable=True),
        sa.Column("body", sa.String(length=4000), nullable=False),
        *_stamps(),
        sa.CheckConstraint(
            "(author_user_id IS NULL) <> (author_account_id IS NULL)",
            name=op.f("ck_support_messages_one_author"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_support_messages_tenant_id_tenants")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "ticket_id"],
            ["support_tickets.tenant_id", "support_tickets.id"],
            name="fk_support_messages_ticket",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "author_user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_support_messages_member",
        ),
        sa.ForeignKeyConstraint(
            ["author_account_id"],
            ["accounts.id"],
            name=op.f("fk_support_messages_author_account_id_accounts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_support_messages")),
    )
    op.create_index(op.f("ix_support_messages_tenant_id"), "support_messages", ["tenant_id"])
    op.create_index(
        "ix_support_messages_ticket", "support_messages", ["tenant_id", "ticket_id", "created_at"]
    )
    _secure("support_messages", tenant_writes=True)

    # Every existing role gets a row for the new right, allowed for Owner and Admin;
    # new clinics get it from the role templates (app/rbac/catalog.py). The schema
    # owner reads every clinic only while row security is not forced on it.
    for table in ("tenant_roles", "role_permissions"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "INSERT INTO role_permissions (id, tenant_id, role_id, key, allowed) "
        "SELECT gen_random_uuid(), r.tenant_id, r.id, 'support:use', "
        "coalesce(r.template_key IN ('owner', 'admin'), false) FROM tenant_roles r "
        "ON CONFLICT (tenant_id, role_id, key) DO NOTHING"
    )
    for table in ("tenant_roles", "role_permissions"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("ALTER TABLE role_permissions NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM role_permissions WHERE key = 'support:use'")
    op.execute("ALTER TABLE role_permissions FORCE ROW LEVEL SECURITY")
    op.drop_table("support_messages")
    op.drop_table("support_tickets")
    op.drop_table("announcement_dismissals")
    op.drop_table("announcement_clinics")
    op.drop_table("announcements")
