"""Announcements to clinics, and clinics' own support tickets to the platform team.

Support tickets are separate from patient tickets (app/tickets): those are worked by
clinic staff, these by platform administrators.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.domain import TenantRecord
from app.core.database.types import IdentityMixin, TimestampMixin

SUPPORT_STATUSES = ("open", "waiting", "closed")
SUPPORT_PRIORITIES = ("low", "normal", "high", "urgent")


class Announcement(IdentityMixin, TimestampMixin, Base):
    """A banner shown in clinic panels between two times."""

    __tablename__ = "announcements"
    __table_args__ = (CheckConstraint("tone IN ('info', 'warning')", name="tone_allowed"),)
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    tone: Mapped[str] = mapped_column(String(10), default="info", server_default="info")
    # Every clinic; when false, only the clinics in announcement_clinics.
    everyone: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Null: shown until someone ends it.
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))


class AnnouncementClinic(Base):
    __tablename__ = "announcement_clinics"
    announcement_id: Mapped[UUID] = mapped_column(
        ForeignKey("announcements.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True, index=True)


class AnnouncementDismissal(Base):
    """Someone closed the banner; it stays closed for them in every clinic."""

    __tablename__ = "announcement_dismissals"
    announcement_id: Mapped[UUID] = mapped_column(
        ForeignKey("announcements.id", ondelete="CASCADE"), primary_key=True
    )
    # A clinic member's user id, or a visiting administrator's account id.
    viewer_id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class SupportTicket(TenantRecord):
    """A clinic asking the platform team for help."""

    __tablename__ = "support_tickets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_support_tickets_tenant_id"),
        CheckConstraint("status IN ('open', 'waiting', 'closed')", name="status_allowed"),
        CheckConstraint("priority IN ('low', 'normal', 'high', 'urgent')", name="priority_allowed"),
        CheckConstraint("last_reply_from IN ('clinic', 'platform')", name="reply_from_allowed"),
        ForeignKeyConstraint(
            ["tenant_id", "opened_by"],
            ["users.tenant_id", "users.id"],
            name="fk_support_tickets_opener",
        ),
        Index("ix_support_tickets_queue", "status", "last_reply_at"),
    )
    subject: Mapped[str] = mapped_column(String(200))
    # open: the platform team owes a reply; waiting: the clinic does; closed: done.
    status: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    priority: Mapped[str] = mapped_column(String(10), default="normal", server_default="normal")
    opened_by: Mapped[UUID]
    last_reply_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_reply_from: Mapped[str] = mapped_column(
        String(10), default="clinic", server_default="clinic"
    )


class SupportMessage(TenantRecord):
    __tablename__ = "support_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "ticket_id"],
            ["support_tickets.tenant_id", "support_tickets.id"],
            name="fk_support_messages_ticket",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "author_user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_support_messages_member",
        ),
        CheckConstraint(
            "(author_user_id IS NULL) <> (author_account_id IS NULL)", name="one_author"
        ),
        Index("ix_support_messages_ticket", "tenant_id", "ticket_id", "created_at"),
    )
    ticket_id: Mapped[UUID]
    # A clinic member, or a platform administrator's account; exactly one.
    author_user_id: Mapped[UUID | None]
    author_account_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    body: Mapped[str] = mapped_column(String(4000))
