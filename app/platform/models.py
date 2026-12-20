from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.types import IdentityMixin, TimestampMixin
from app.platform.prices import DEFAULT_RUPEES_PER_DOLLAR


class PlatformAuditEvent(IdentityMixin, Base):
    """Account and platform activity: sign-ins, security changes, workspace visits.

    Append-only. The API login reads rows back only for a platform administrator.
    """

    __tablename__ = "platform_audit_events"
    # The account that acted.
    user_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    action: Mapped[str] = mapped_column(String(80))
    request_id: Mapped[UUID]
    resource_id: Mapped[UUID | None]
    tenant_id: Mapped[UUID | None] = mapped_column(index=True)
    support_session_id: Mapped[UUID | None] = mapped_column(index=True)
    http_method: Mapped[str | None] = mapped_column(String(10))
    route: Mapped[str | None] = mapped_column(String(200))


class PlatformConnection(IdentityMixin, TimestampMixin, Base):
    """A provider account the platform owns: every clinic without its own uses this one.

    One row per purpose. The secret is stored only as AES-GCM ciphertext.
    """

    __tablename__ = "platform_connections"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('telephony', 'telephony_telnyx', 'stt', 'tts', 'llm', 'email', "
            "'google_calendar', 'microsoft_calendar')",
            name="purpose_allowed",
        ),
        CheckConstraint(
            "status IN ('saved_unverified', 'verified', 'invalid')", name="status_allowed"
        ),
    )
    purpose: Mapped[str] = mapped_column(String(20), unique=True)
    provider: Mapped[str] = mapped_column(String(30))
    # A Google client ID is longer than most account IDs.
    account_identifier: Mapped[str | None] = mapped_column(String(200))
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    key_id: Mapped[str] = mapped_column(String(64))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    # Last characters of the secret, so an administrator can tell which one is saved.
    display_suffix: Mapped[str] = mapped_column(String(8), default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), default="saved_unverified")
    error_code: Mapped[str | None] = mapped_column(String(40))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))


class PlatformSettings(TimestampMixin, Base):
    """Product-wide choices of the platform administrators. Always exactly one row."""

    __tablename__ = "platform_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("session_minutes BETWEEN 5 AND 720", name="session_minutes_range"),
        CheckConstraint(
            "speaking_speed IN ('slow', 'normal', 'fast', 'very_fast')",
            name="speaking_speed_choice",
        ),
        CheckConstraint(
            "rupees_per_dollar > 0 AND rupees_per_dollar <= 1000", name="rupees_per_dollar_range"
        ),
    )
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    product_name: Mapped[str] = mapped_column(String(100), default="Voxteron")
    support_email: Mapped[str] = mapped_column(String(254), default="", server_default="")
    # How long a platform administrator stays signed in.
    session_minutes: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    # How fast the receptionist speaks on every clinic's calls.
    speaking_speed: Mapped[str] = mapped_column(
        String(10), default="normal", server_default="normal"
    )
    # Sarvam bills in rupees; usage screens show dollars at this rate.
    rupees_per_dollar: Mapped[float] = mapped_column(
        Numeric(10, 4), default=DEFAULT_RUPEES_PER_DOLLAR, server_default="94.64"
    )
    # What a new clinic starts with; empty while the product's own defaults are in use.
    workspace_defaults: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class WorkspaceCreation(IdentityMixin, TimestampMixin, Base):
    """Who created a clinic and with which request, so a retried request creates nothing new.

    Also remembers the clinic's first owner and location. The table keeps its original
    name.
    """

    __tablename__ = "tenant_onboardings"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_tenant_onboardings_tenant_id"),
        UniqueConstraint("creator_id", "key_digest", name="uq_tenant_onboardings_creation_key"),
        ForeignKeyConstraint(["tenant_id", "admin_id"], ["users.tenant_id", "users.id"]),
        ForeignKeyConstraint(["tenant_id", "location_id"], ["locations.tenant_id", "locations.id"]),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    admin_id: Mapped[UUID]
    location_id: Mapped[UUID]
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    key_digest: Mapped[str] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64))


class PlatformStatus(Base):
    """What the worker last saw of its own queues. At most one row.

    Counts only. The time it was written is also the proof that the worker is running.
    """

    __tablename__ = "platform_status"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    worker_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    queues: Mapped[dict[str, Any]] = mapped_column(JSONB)


class FeatureFlag(Base):
    """One switchable feature. Keys are fixed in app/platform/flags.py; rows are seeded."""

    __tablename__ = "feature_flags"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    # On for every clinic. When false, only the clinics listed for it have it.
    everyone: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )


class FeatureFlagClinic(Base):
    """A clinic that has a feature before everyone does."""

    __tablename__ = "feature_flag_clinics"
    key: Mapped[str] = mapped_column(ForeignKey("feature_flags.key"), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class PlatformVoice(Base):
    """A voice clinics on the platform's voice account may choose. None listed: any."""

    __tablename__ = "platform_voices"
    voice_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ClinicTemplate(IdentityMixin, TimestampMixin, Base):
    """A named set of starting settings, such as for a dental clinic (WorkspaceDefaults)."""

    __tablename__ = "clinic_templates"
    __table_args__ = (UniqueConstraint("name", name="uq_clinic_templates_name"),)
    name: Mapped[str] = mapped_column(String(80))
    # A short word for the kind of clinic, e.g. "Dental"; may be empty.
    kind: Mapped[str] = mapped_column(String(40), default="", server_default="")
    defaults: Mapped[dict[str, Any]] = mapped_column(JSONB)
