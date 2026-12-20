"""Replies to a reminder: "1" confirms, "2" cancels, answered by the server.

Reminder texts end with "Reply 1 to confirm or 2 to cancel." A short reply of one of
those, in any of the call languages, from the number a reminder went to in the last
three days, for an appointment still to come, is acted on at once: confirming marks
the appointment confirmed; cancelling cancels it as the patient would on a call (their
own or a family member's they booked, within the clinic's notice period). Anything
else goes to the receptionist as usual.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.wording import spoken
from app.appointments.commands import BookAppointment, CancelAppointment
from app.appointments.errors import TooLateToChangeError
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.appointments.waitlist import WaitlistEntry, pending_offer
from app.auth.context import ActorType, RequestContext
from app.calendar_sync.service import CalendarService
from app.clinic.repository import ScheduleRepository
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ApplicationError
from app.messaging.models import Conversation
from app.notifications.models import OutboundMessage
from app.notifications.templates import when
from app.patients.models import Patient
from app.settings.store import load_settings
from app.tickets.service import open_ticket

Choice = Literal["confirm", "cancel"]
_WORD = re.compile(r"(?:[^\W_]|[ऀ-ൿ])+")
# How long after a reminder a bare "1" or "2" is taken as its answer.
REPLY_WINDOW = timedelta(days=3)
_CONFIRM = frozenset(
    [
        "1",
        "yes",
        "y",
        "ok",
        "okay",
        "confirm",
        "confirmed",
        "हाँ",
        "हां",
        "हा",
        "जी",
        "haan",
        "han",
        "ha",
        "ji",
        "હા",
        "હાં",
        "ja",
        "sí",
        "si",
        "oui",
        "sim",
    ]
)
_CANCEL = frozenset(
    ["2", "cancel", "रद्द", "कैंसल", "રદ", "કેન્સલ", "cancelar", "annuler", "absagen", "stornieren"]
)


def reply_choice(text: str) -> Choice | None:
    """A reply that is only a confirmation or only a cancellation ("1", "हाँ जी",
    "cancel please"); None for anything that says more."""
    # Indian scripts' vowel signs are part of the word ("हाँ"), as in app/knowledge/digest.
    words = _WORD.findall(text.casefold())
    words = [word for word in words if word not in {"please", "pls", "plz", "karo", "kar", "do"}]
    if not words or len(words) > 3:
        return None
    if all(word in _CONFIRM for word in words):
        return "confirm"
    if all(word in _CANCEL for word in words):
        return "cancel"
    return None


async def _reminded(
    session: AsyncSession,
    tenant_id: UUID,
    contact: str,
    conversation_id: UUID,
    appointment_id: UUID | None,
) -> tuple[Appointment, UUID | None] | None:
    if appointment_id is None:
        return None
    appointment = await session.get(Appointment, appointment_id)
    if (
        appointment is None
        or appointment.status != "booked"
        or appointment.starts_at <= datetime.now(UTC)
    ):
        return None
    patient = await session.scalar(
        select(Conversation.patient_id).where(
            Conversation.tenant_id == tenant_id,
            Conversation.channel == "sms",
            Conversation.id == conversation_id,
            Conversation.contact == contact,
        )
    )
    if patient is None or not await session.scalar(
        select(Patient.id).where(
            Patient.tenant_id == tenant_id,
            Patient.id == appointment.patient_id,
            (Patient.id == patient) | (Patient.contact_patient_id == patient),
        )
    ):
        return None
    return appointment, patient


async def answer_reminder_reply(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    conversation_id: UUID,
    contact: str | None,
    text: str,
    language: str,
    calendar: CalendarService | None = None,
) -> str | None:
    """The server's answer to a reminder reply, or None when it is not one."""
    choice = reply_choice(text)
    if choice is None or not contact:
        return None
    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        # A queued, failed or expired offer cannot consume a reply meant for a reminder.
        latest = await session.scalar(
            select(OutboundMessage)
            .where(
                OutboundMessage.tenant_id == tenant_id,
                OutboundMessage.kind.in_(("reminder", "waitlist_offer")),
                OutboundMessage.channel == "sms",
                OutboundMessage.status == "sent",
                OutboundMessage.recipient == contact,
                OutboundMessage.via
                == select(Conversation.via)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.id == conversation_id,
                    Conversation.contact == contact,
                )
                .scalar_subquery(),
                OutboundMessage.sent_at >= datetime.now(UTC) - REPLY_WINDOW,
            )
            .order_by(OutboundMessage.sent_at.desc(), OutboundMessage.id)
            .limit(1)
        )
    if latest is None:
        return None
    if latest.kind == "waitlist_offer":
        if choice != "confirm":
            return None
        return await _take_offer(
            sessions, tenant_id, conversation_id, contact, language, latest.dedupe_key, calendar
        )
    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        found = await _reminded(session, tenant_id, contact, conversation_id, latest.appointment_id)
        if found is None:
            return None
        appointment, patient = found
        system = RequestContext(uuid4(), tenant_id, None, ActorType.SYSTEM)
        timezone = (
            await ScheduleRepository(session, system).timezone(appointment.provider_id)
            or (await load_settings(session, tenant_id)).clinic.timezone
        )
        at = when(appointment.starts_at, timezone, language)
        if choice == "confirm":
            appointment.confirmed_at = datetime.now(UTC)
            return spoken(language, "reply_confirmed", time=at)
        appointment_id, version = appointment.id, appointment.version
    if patient is None:
        # A number several patients share: the receptionist asks whose it is.
        return None
    context = RequestContext(
        uuid4(),
        tenant_id,
        None,
        ActorType.CALLER,
        conversation_id=conversation_id,
        patient_id=patient,
    )
    try:
        await AppointmentService(UnitOfWork(sessions)).cancel(
            context,
            appointment_id,
            CancelAppointment(expected_version=version),
            f"reply-cancel:{appointment_id}:{version}",
        )
    except TooLateToChangeError:
        return spoken(language, "reply_too_late")
    except ApplicationError:
        return None
    return spoken(language, "reply_cancelled", time=at)


async def _take_offer(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    conversation_id: UUID,
    contact: str,
    language: str,
    message_key: str,
    calendar: CalendarService | None,
) -> str | None:
    """Book a waitlist offer held for this number; None when there is none."""
    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        entry = await pending_offer(session, tenant_id, contact)
        if (
            entry is None
            or entry.offered_starts_at is None
            or entry.offered_provider_id is None
            or message_key != entry.offer_key
        ):
            return None
        caller = await session.scalar(
            select(Conversation.patient_id).where(
                Conversation.tenant_id == tenant_id,
                Conversation.channel == "sms",
                Conversation.id == conversation_id,
                Conversation.contact == contact,
            )
        )
        offer = (
            entry.id,
            entry.patient_id,
            entry.offered_provider_id,
            entry.offered_service_id or entry.service_id,
            entry.offered_starts_at,
            entry.language or language,
        )
    entry_id, patient_id, provider_id, service_id, starts_at, said_in = offer
    if caller is None:
        return None
    context = RequestContext(
        uuid4(),
        tenant_id,
        None,
        ActorType.CALLER,
        conversation_id=conversation_id,
        patient_id=caller,
    )
    try:
        booked = await AppointmentService(UnitOfWork(sessions), calendar).book(
            context,
            BookAppointment(
                provider_id=provider_id,
                patient_id=patient_id,
                service_id=service_id,
                starts_at=starts_at,
            ),
            message_key,
            waitlist_offer=(entry_id, contact, message_key),
        )
    except ApplicationError:
        # Someone else said yes first, or the time went another way.
        async with sessions.begin() as session:
            await set_tenant_scope(session, tenant_id)
            current = await session.get(WaitlistEntry, entry_id, with_for_update=True)
            if (
                current
                and current.status == "offered"
                and current.offered_starts_at == starts_at
                and message_key == current.offer_key
            ):
                current.status = "waiting"
        return spoken(said_in, "waitlist_gone")
    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        timezone = (
            await ScheduleRepository(session, context).timezone(provider_id)
            or (await load_settings(session, tenant_id)).clinic.timezone
        )
    return spoken(
        said_in,
        "waitlist_booked",
        time=when(booked.starts_at, timezone, said_in),
        reference=booked.reference,
    )


# How long after the feedback text a bare 1 to 5 is taken as its answer.
FEEDBACK_WINDOW = timedelta(days=3)
_SCORE = re.compile(r"^\s*([1-5])(?:\s*/\s*5)?\s*[.!]?\s*$")
_STARS = re.compile(r"^\s*(⭐{1,5})\s*$")


def feedback_score(text: str) -> int | None:
    """A reply that is only a rating: "4", "5/5", "⭐⭐⭐"."""
    plain = _SCORE.match(text)
    if plain:
        return int(plain.group(1))
    stars = _STARS.match(text)
    return len(stars.group(1)) if stars else None


async def answer_feedback_reply(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    conversation_id: UUID,
    contact: str | None,
    text: str,
    language: str,
) -> str | None:
    """A rating in answer to the after-visit text, when that text is the newest one this
    number was sent: kept on the appointment, thanked (with the review link for a 4 or
    5), and a 1 to 3 is passed to the team. None when it is not one."""
    score = feedback_score(text)
    if score is None or not contact:
        return None
    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        latest = (
            await session.execute(
                select(OutboundMessage.kind, OutboundMessage.appointment_id)
                .where(
                    OutboundMessage.tenant_id == tenant_id,
                    OutboundMessage.channel == "sms",
                    OutboundMessage.status == "sent",
                    OutboundMessage.recipient == contact,
                    OutboundMessage.kind.in_(("feedback", "reminder", "waitlist_offer")),
                    OutboundMessage.sent_at >= datetime.now(UTC) - FEEDBACK_WINDOW,
                )
                .order_by(OutboundMessage.sent_at.desc())
                .limit(1)
            )
        ).first()
        if latest is None or latest[0] != "feedback" or latest[1] is None:
            # A "1" after a reminder confirms it; that is answered elsewhere.
            return None
        appointment = await session.get(Appointment, latest[1])
        if appointment is None or appointment.feedback_score is not None:
            return None
        appointment.feedback_score, appointment.feedback_at = score, datetime.now(UTC)
        settings = await load_settings(session, tenant_id)
        if score <= 3:
            await open_ticket(
                session,
                tenant_id,
                source="sms",
                subject=f"A patient rated their visit {score} out of 5",
                description="They answered the after-visit text. Please get in touch with them.",
                category="feedback",
                patient_id=appointment.patient_id,
                contact=contact,
                conversation_id=conversation_id,
                appointment_id=appointment.id,
                dedupe_key=f"feedback:{appointment.id}",
                author="assistant",
            )
            return spoken(language, "feedback_sorry")
        link = settings.notifications.review_link
        if link:
            return spoken(language, "feedback_review", link=link)
        return spoken(language, "feedback_thanks")
