"""The waitlist: patients waiting for a time; a cancelled time is offered to them.

A cancellation queues matching offers according to workspace priority, capacity and
expiry. A reply to a sent offer still has to acquire the appointment. Expired entries
are eligible again when a new opening is matched.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.ai.wording import spoken
from app.appointments.models import Appointment
from app.auth.context import RequestContext
from app.core.database.base import Base
from app.core.database.domain import TenantRecord
from app.core.database.unit_of_work import Transaction
from app.messaging.models import Conversation
from app.notifications.models import OutboundMessage
from app.notifications.templates import when
from app.patients.models import Patient
from app.settings.store import load_settings

# How long a texted offer is held for its person before the next one is asked.
OFFER_HOLD = timedelta(minutes=30)


class WaitlistOpening(Base):
    __tablename__ = "waitlist_openings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "appointment_id"], ["appointments.tenant_id", "appointments.id"]
        ),
        Index("ix_waitlist_openings_due", "due_at"),
    )
    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    appointment_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True, server_default="0")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WaitlistEntry(TenantRecord):
    __tablename__ = "waitlist_entries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('waiting', 'offered', 'booked', 'removed')", name="status_allowed"
        ),
        CheckConstraint("latest >= earliest", name="window"),
        CheckConstraint("priority BETWEEN 0 AND 100", name="priority_range"),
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
    priority: Mapped[int] = mapped_column(server_default="0")
    name: Mapped[str] = mapped_column(String(120), default="", server_default="")
    contact: Mapped[str] = mapped_column(String(16))
    language: Mapped[str] = mapped_column(String(10), default="en", server_default="en")
    earliest: Mapped[date] = mapped_column(Date)
    latest: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="waiting", server_default="waiting")
    offered_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offered_provider_id: Mapped[UUID | None] = mapped_column()
    offer_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offered_service_id: Mapped[UUID | None] = mapped_column()
    offered_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offered_version: Mapped[int] = mapped_column(server_default="0")
    offered_for: Mapped[UUID | None] = mapped_column()

    @property
    def offer_key(self) -> str:
        return offer_key(self.id, self.offered_for, self.offered_version)


def offer_key(identity: UUID, visit: UUID | None, version: int) -> str:
    return f"waitlist:{identity}:{visit}" + (f":{version}" if version else "")


class SetPriority(BaseModel):
    model_config = ConfigDict(extra="forbid")
    priority: int = Field(ge=0, le=100)
    expected: int = Field(ge=0, le=100)


class WaitlistView(BaseModel):
    priority: int | None = None
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    patient_id: UUID
    provider_id: UUID | None
    name: str
    earliest: date
    latest: date
    status: Literal["waiting", "offered", "booked", "removed"]
    offer_expires_at: datetime | None = None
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


def _expired(now: datetime) -> Any:
    return (WaitlistEntry.offer_expires_at <= now) | (
        WaitlistEntry.offer_expires_at.is_(None) & (WaitlistEntry.offered_at < now - OFFER_HOLD)
    )


def rank_by(priority: str) -> Any:
    if priority == "staff":
        return WaitlistEntry.priority.desc()
    if priority == "earliest_deadline":
        return WaitlistEntry.latest
    return WaitlistEntry.created_at


async def offer_freed_time(
    context: RequestContext,
    tx: Transaction,
    appointment: Appointment,
    opening: WaitlistOpening | None = None,
    *,
    freed_start: datetime | None = None,
) -> int:
    from app.appointments.availability import (
        appointment_duration,
        require_service_history,
        resource_busy,
    )
    from app.appointments.errors import (
        NotThisDoctorError,
        ServiceRequirementError,
        SlotUnavailableError,
    )
    from app.core.errors import NotFoundError

    session, tenant_id = tx.appointments.session, context.tenant_id
    now = datetime.now(UTC)
    settings = await tx.schedule.settings()
    if not settings.waitlist_enabled or (opening and not settings.scheduling.successive_offers):
        return 0
    start = (opening.starts_at if opening else freed_start) or appointment.starts_at
    version = opening.version if opening else appointment.version
    provider = await tx.providers.get(appointment.provider_id)
    if not provider:
        return 0
    rules = settings.scheduling.for_booking(
        provider.location_id, provider.id, appointment.service_id
    )
    latest = start - timedelta(minutes=rules.minimum_notice_minutes)
    if (
        any(item.staff_only for item in rules.overrides)
        or latest <= now
        or start > now + timedelta(days=rules.booking_horizon_days)
    ):
        return 0
    calendar = await tx.schedule.calendar(provider.id, settings)
    if calendar is None or not calendar.scheduled(start, rules.class_times):
        return 0
    timezone = calendar.timezone
    day = start.astimezone(ZoneInfo(timezone)).date()
    try:
        minutes, cleanup = await appointment_duration(
            tx, rules, appointment.service_id, provider.id
        )
        end = calendar.require_bookable(start, minutes)
    except (NotFoundError, NotThisDoctorError, SlotUnavailableError):
        return 0
    occupied = await tx.appointments.between(provider.id, start, end)
    if len(occupied) >= rules.seat_limit or any(
        not row.class_id
        or row.service_id != appointment.service_id
        or row.starts_at != start
        or row.ends_at != end
        for row in occupied
    ):
        return 0
    if await tx.schedule.calendar_busy(provider.id, start, end) or await resource_busy(
        context,
        tx,
        rules,
        appointment.service_id,
        start,
        end,
        class_id=occupied[0].class_id if occupied else None,
    ):
        return 0
    contacted = select(OutboundMessage.recipient).where(
        OutboundMessage.tenant_id == tenant_id,
        OutboundMessage.kind == "waitlist_offer",
        OutboundMessage.appointment_id == appointment.id,
        OutboundMessage.dedupe_key.endswith(
            f":{appointment.id}:{version}" if version else f":{appointment.id}"
        ),
    )
    active = select(WaitlistEntry.contact).where(
        WaitlistEntry.tenant_id == tenant_id, WaitlistEntry.status == "offered", ~_expired(now)
    )
    conflicts = select(Appointment.patient_id).where(
        Appointment.tenant_id == tenant_id,
        Appointment.status == "booked",
        Appointment.starts_at < end - timedelta(minutes=cleanup),
        func.coalesce(Appointment.service_ends_at, Appointment.ends_at) > start,
    )
    entries = (
        await session.scalars(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.tenant_id == tenant_id,
                (WaitlistEntry.status == "waiting")
                | ((WaitlistEntry.status == "offered") & _expired(now)),
                (WaitlistEntry.service_id == appointment.service_id)
                | WaitlistEntry.service_id.is_(None),
                ~WaitlistEntry.contact.in_(contacted),
                ~WaitlistEntry.contact.in_(active),
                ~WaitlistEntry.patient_id.in_(conflicts),
                ~WaitlistEntry.contact.in_(
                    select(Patient.phone).where(
                        Patient.tenant_id == tenant_id,
                        Patient.sms_opt_out.is_(True),
                        Patient.phone.is_not(None),
                    )
                ),
                (WaitlistEntry.provider_id == appointment.provider_id)
                | WaitlistEntry.provider_id.is_(None),
                WaitlistEntry.earliest <= day,
                WaitlistEntry.latest >= day,
                # Not the person whose appointment it was.
                WaitlistEntry.patient_id != appointment.patient_id,
            )
            .order_by(
                rank_by(rules.waitlist_priority),
                WaitlistEntry.created_at,
                WaitlistEntry.id,
            )
            .limit(max(20, rules.offer_recipients * 3))
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not entries:
        return 0
    sender = await tx.messages.sender_number(appointment.provider_id, provider.location_id)
    if sender is None:
        return 0
    recipients: set[str] = set()
    count = 0
    expiry = min(now + timedelta(minutes=rules.offer_minutes), latest)
    whatsapp: set[str | None] = set()
    if rules.waitlist_prefer_whatsapp:
        # The entire offer must fit the provider's existing customer-service window.
        whatsapp.update(
            await session.scalars(
                select(Conversation.contact).where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.via == "whatsapp",
                    Conversation.contact.in_([entry.contact for entry in entries]),
                    Conversation.clinic_number == sender,
                    Conversation.whatsapp_until > expiry,
                    Conversation.status == "open",
                )
            )
        )
    service_name = (
        (await tx.schedule.service_names({appointment.service_id})).get(appointment.service_id)
        if appointment.service_id
        else None
    )
    if appointment.service_id and not service_name:
        return 0
    for entry in entries:
        if count >= rules.offer_recipients:
            break
        if entry.contact in recipients:
            continue
        try:
            await require_service_history(
                context, tx, entry.patient_id, rules, appointment.service_id, start
            )
        except ServiceRequirementError:
            continue
        recipients.add(entry.contact)
        count += 1
        entry.status = "offered"
        entry.offered_at = now
        entry.offer_expires_at = expiry
        entry.offered_starts_at = start
        entry.offered_provider_id = appointment.provider_id
        entry.offered_for = appointment.id
        entry.offered_version = version
        entry.offered_service_id = appointment.service_id
        entry.offered_ends_at = end
        await tx.messages.enqueue(
            appointment_id=appointment.id,
            channel="sms",
            kind="waitlist_offer",
            via="whatsapp" if entry.contact in whatsapp else "sms",
            recipient=entry.contact,
            sender=sender,
            body=(f"{service_name} — " if service_name else "")
            + spoken(
                entry.language,
                "waitlist_offer",
                time=when(start, timezone, entry.language),
            ),
            dedupe_key=entry.offer_key,
        )
    if count and rules.successive_offers and expiry < latest:
        if opening:
            opening.due_at = expiry
        else:
            session.add(
                WaitlistOpening(
                    tenant_id=tenant_id,
                    appointment_id=appointment.id,
                    due_at=expiry,
                    version=version,
                    starts_at=start,
                )
            )
    return count


async def offer_sendable(session: AsyncSession, tenant_id: UUID, key: str, recipient: str) -> bool:
    """A delayed worker must not send a withdrawn, superseded or expired offer."""
    try:
        prefix, identity, visit, *_ = key.split(":")
        entry_id, appointment_id = UUID(identity), UUID(visit)
    except ValueError:
        return False
    settings = await load_settings(session, tenant_id)
    if prefix != "waitlist" or not settings.waitlist_enabled:
        return False
    active = (
        await session.execute(
            select(
                WaitlistEntry.offered_version,
                WaitlistEntry.offered_provider_id.label("provider_id"),
                WaitlistEntry.offered_service_id.label("service_id"),
                WaitlistEntry.offered_starts_at.label("starts_at"),
                WaitlistEntry.offered_ends_at.label("ends_at"),
            ).where(
                WaitlistEntry.tenant_id == tenant_id,
                WaitlistEntry.id == entry_id,
                WaitlistEntry.status == "offered",
                WaitlistEntry.offered_for == appointment_id,
                ~_expired(datetime.now(UTC)),
            )
        )
    ).one_or_none()
    if not active or key != offer_key(entry_id, appointment_id, active.offered_version):
        return False
    opening = (
        active
        if active.ends_at
        else (
            await session.execute(
                select(
                    Appointment.provider_id,
                    Appointment.service_id,
                    Appointment.starts_at,
                    Appointment.ends_at,
                ).where(
                    Appointment.tenant_id == tenant_id,
                    Appointment.id == appointment_id,
                    Appointment.status == "cancelled",
                )
            )
        ).one_or_none()
    )
    if not opening or not opening.provider_id or not opening.starts_at or not opening.ends_at:
        return False
    limit = settings.scheduling.for_booking(
        None, opening.provider_id, opening.service_id
    ).seat_limit
    reserved = (
        await session.execute(
            select(
                Appointment.class_id,
                Appointment.service_id,
                Appointment.starts_at,
                Appointment.ends_at,
            )
            .where(
                Appointment.tenant_id == tenant_id,
                Appointment.provider_id == opening.provider_id,
                Appointment.status == "booked",
                Appointment.starts_at < opening.ends_at,
                Appointment.ends_at > opening.starts_at,
            )
            .limit(limit)
        )
    ).all()
    if len(reserved) >= limit or any(
        not row.class_id
        or row.service_id != opening.service_id
        or row.starts_at != opening.starts_at
        or row.ends_at != opening.ends_at
        for row in reserved
    ):
        return False
    return not await session.scalar(
        select(Patient.id)
        .where(
            Patient.tenant_id == tenant_id,
            Patient.phone == recipient,
            Patient.sms_opt_out.is_(True),
        )
        .limit(1)
    )


async def pending_offer(
    session: AsyncSession, tenant_id: UUID, contact: str
) -> WaitlistEntry | None:
    """An offer texted to this number and still held for them."""
    if not (await load_settings(session, tenant_id)).waitlist_enabled:
        return None
    offers = await session.scalars(
        select(WaitlistEntry)
        .where(
            WaitlistEntry.tenant_id == tenant_id,
            WaitlistEntry.status == "offered",
            WaitlistEntry.contact == contact,
            ~_expired(datetime.now(UTC)),
        )
        .order_by(WaitlistEntry.offered_at.desc())
        .limit(2)
        .with_for_update()
    )
    rows = offers.all()
    # A generic reply cannot distinguish two offers on a shared number.
    return rows[0] if len(rows) == 1 else None
