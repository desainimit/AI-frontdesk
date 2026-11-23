"""The waitlist: patients waiting for a time; a cancelled time is offered to them.

A caller who wants a time that is not free joins it (the receptionist's join_waitlist).
When an appointment is cancelled, the worker offers its time by text to the first
entry still waiting that matches (the doctor, or any; the dates), oldest first. "Yes"
(or "1") to that text within the hold books it for them (app/messaging/replies.py);
an offer not answered in time goes to the next one.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKeyConstraint, Index, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.ai.wording import spoken
from app.core.database.domain import TenantRecord
from app.notifications.templates import when

# How long a texted offer is held for its person before the next one is asked.
OFFER_HOLD = timedelta(minutes=30)


class WaitlistEntry(TenantRecord):
    __tablename__ = "waitlist_entries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('waiting', 'offered', 'booked', 'removed')", name="status_allowed"
        ),
        CheckConstraint("latest >= earliest", name="window"),
        ForeignKeyConstraint(
            ["tenant_id", "patient_id"],
            ["patients.tenant_id", "patients.id"],
            name="fk_waitlist_entries_patient",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "provider_id"],
            ["providers.tenant_id", "providers.id"],
            name="fk_waitlist_entries_provider",
        ),
        Index("ix_waitlist_entries_open", "tenant_id", "status", "created_at"),
    )
    patient_id: Mapped[UUID] = mapped_column(nullable=False)
    provider_id: Mapped[UUID | None] = mapped_column()
    service_id: Mapped[UUID | None] = mapped_column()
    name: Mapped[str] = mapped_column(String(120), default="", server_default="")
    contact: Mapped[str] = mapped_column(String(16))
    language: Mapped[str] = mapped_column(String(10), default="en", server_default="en")
    earliest: Mapped[date] = mapped_column(Date)
    latest: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="waiting", server_default="waiting")
    offered_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offered_provider_id: Mapped[UUID | None] = mapped_column()
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The cancelled appointment whose time was offered.
    offered_for: Mapped[UUID | None] = mapped_column()


class WaitlistView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    patient_id: UUID
    provider_id: UUID | None
    name: str
    earliest: date
    latest: date
    status: Literal["waiting", "offered", "booked", "removed"]
    offered_starts_at: datetime | None
    created_at: datetime


def new_entry(
    tenant_id: UUID,
    patient_id: UUID,
    contact: str,
    earliest: date,
    latest: date,
    *,
    provider_id: UUID | None = None,
    service_id: UUID | None = None,
    name: str = "",
    language: str = "en",
) -> WaitlistEntry:
    return WaitlistEntry(
        id=uuid4(),
        tenant_id=tenant_id,
        patient_id=patient_id,
        provider_id=provider_id,
        service_id=service_id,
        name=name[:120],
        contact=contact,
        language=language[:10],
        earliest=earliest,
        latest=max(latest, earliest),
        status="waiting",
    )


# A freed time is offered to this many people at once; the first to say yes books it.
OFFERED_AT_ONCE = 3


def _free(now: datetime) -> Any:
    """Waiting, or offered a time they did not answer in time."""
    return (WaitlistEntry.status == "waiting") | (
        (WaitlistEntry.status == "offered") & (WaitlistEntry.offered_at < now - OFFER_HOLD)
    )


async def offer_freed_time(
    session: AsyncSession,
    messages: Any,
    tenant_id: UUID,
    appointment: Any,
    timezone: str,
) -> int:
    """Offer a cancelled appointment's time to those waiting for it, oldest first: by
    text, in their language. Returns how many were offered it."""
    now = datetime.now(UTC)
    if appointment.starts_at <= now:
        return 0
    day = appointment.starts_at.astimezone(ZoneInfo(timezone)).date()
    entries = (
        await session.scalars(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.tenant_id == tenant_id,
                _free(now),
                (WaitlistEntry.provider_id == appointment.provider_id)
                | WaitlistEntry.provider_id.is_(None),
                WaitlistEntry.earliest <= day,
                WaitlistEntry.latest >= day,
                # Not the person whose appointment it was.
                WaitlistEntry.patient_id != appointment.patient_id,
            )
            .order_by(WaitlistEntry.created_at)
            .limit(OFFERED_AT_ONCE)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not entries:
        return 0
    sender = await messages.sender_number(appointment.provider_id)
    if sender is None:
        return 0
    for entry in entries:
        entry.status = "offered"
        entry.offered_at = now
        entry.offered_starts_at = appointment.starts_at
        entry.offered_provider_id = appointment.provider_id
        entry.offered_for = appointment.id
        await messages.enqueue(
            channel="sms",
            kind="waitlist_offer",
            recipient=entry.contact,
            sender=sender,
            body=spoken(
                entry.language,
                "waitlist_offer",
                time=when(appointment.starts_at, timezone, entry.language),
            ),
            dedupe_key=f"waitlist:{entry.id}:{appointment.id}",
        )
    return len(entries)


async def pending_offer(
    session: AsyncSession, tenant_id: UUID, contact: str
) -> WaitlistEntry | None:
    """An offer texted to this number and still held for them."""
    return await session.scalar(
        select(WaitlistEntry)
        .where(
            WaitlistEntry.tenant_id == tenant_id,
            WaitlistEntry.status == "offered",
            WaitlistEntry.contact == contact,
            WaitlistEntry.offered_at >= datetime.now(UTC) - OFFER_HOLD,
        )
        .order_by(WaitlistEntry.offered_at.desc())
        .limit(1)
        .with_for_update()
    )
