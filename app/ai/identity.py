"""Who the person is, decided by the server and never by what the model was told.

A number that belongs to exactly one patient identifies that patient. A number the
clinic does not know can be registered as a new patient. On the phone, reception can
also issue a short code (see `CallPatientAccess`).
"""

from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.caller_check import names_match
from app.ai.session import Session
from app.appointments.models import Appointment
from app.appointments.waitlist import WaitlistEntry, new_entry
from app.calls.models import Call
from app.clinic.models import Service
from app.conversation.state import (
    ConversationState,
    IdentifierType,
    IdentityState,
    VerificationStatus,
)
from app.core.database.unit_of_work import enter_tenant_scope
from app.messaging.models import Conversation
from app.patients.models import Patient
from app.providers.models import Provider
from app.settings.store import load_settings
from app.tickets.service import open_ticket


class ContactIdentity:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def recognise(self, session: Session, state: ConversationState) -> bool:
        """Tie the conversation to the one patient whose number this is, if there is one."""
        if state.identity_state.is_verified:
            return True
        if not session.contact or state.identity_state.status == VerificationStatus.FAILED:
            return False
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            matches = (
                await database.scalars(
                    select(Patient.id)
                    .where(
                        Patient.tenant_id == session.tenant_id,
                        Patient.phone == session.contact,
                        # A child or parent booked under this number is not the caller.
                        Patient.contact_patient_id.is_(None),
                        Patient.merged_into_id.is_(None),
                    )
                    .limit(2)
                )
            ).all()
            if len(matches) != 1:
                # Nobody, or a number shared by several patients: not enough to go on.
                return False
            await self._bind(database, session, matches[0])
        self._remember(state, matches[0])
        return True

    async def confirm(
        self, session: Session, state: ConversationState, name: str, number: int | None
    ) -> tuple[UUID, str] | None:
        """The patient and their name on file when the caller's details match them.

        With an appointment number: the patient that appointment belongs to, if the name
        is theirs. Without one: the patient this number already belongs to, if the name
        is theirs. Nothing is told about a mismatch, so it cannot be used to probe.
        """
        identity = state.identity_state
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            if number is not None:
                patient_id = await database.scalar(
                    select(Appointment.patient_id).where(
                        Appointment.tenant_id == session.tenant_id, Appointment.number == number
                    )
                )
            else:
                patient_id = identity.patient_id if identity.is_verified else None
            if patient_id is None:
                return None
            on_file = await database.scalar(
                select(Patient.display_name).where(
                    Patient.tenant_id == session.tenant_id, Patient.id == patient_id
                )
            )
            if on_file is None or not names_match(name, on_file):
                return None
            await self._bind(database, session, patient_id)
        return patient_id, on_file

    async def register(
        self,
        session: Session,
        state: ConversationState,
        name: str,
        *,
        unsure: bool = False,
        born: date | None = None,
    ) -> bool:
        """Add the person as a new patient under the number they are using. `unsure`: the
        caller could not confirm the name as heard, so the team is asked to check it."""
        if not session.contact or not session.writes:
            return False
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            patient = Patient(
                tenant_id=session.tenant_id,
                display_name=name.strip()[:200],
                phone=session.contact,
                language=state.language[:10],
                date_of_birth=born,
            )
            database.add(patient)
            await database.flush()
            await self._bind(database, session, patient.id)
            if unsure:
                on_call = session.provider_call_id is not None
                await open_ticket(
                    database,
                    session.tenant_id,
                    source="call" if on_call else "sms",
                    subject="Check a new patient's name",
                    description=(
                        f'Registered on a call as "{patient.display_name}". The caller could '
                        "not confirm the spelling; please check it with them."
                    ),
                    patient_id=patient.id,
                    contact=session.contact,
                    call_id=session.conversation_id if on_call else None,
                    conversation_id=None if on_call else session.conversation_id,
                    author="assistant",
                )
        self._remember(state, patient.id)
        return True

    async def booked_for(
        self, session: Session, state: ConversationState, name: str
    ) -> tuple[UUID | None, str] | None:
        """Who an appointment the caller books for someone else is for. None: the name is
        the caller's own. Otherwise their family member of that name on file and that
        name, or no one yet (None) and the name as said. Reads only."""
        caller = state.identity_state.patient_id if state.identity_state.is_verified else None
        if caller is None:
            return None
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            return await self._booked_for(database, session, caller, name)

    @staticmethod
    async def _booked_for(
        database: AsyncSession, session: Session, caller: UUID, name: str
    ) -> tuple[UUID | None, str] | None:
        own = await database.scalar(
            select(Patient.display_name).where(
                Patient.tenant_id == session.tenant_id, Patient.id == caller
            )
        )
        if own is not None and names_match(name, own):
            return None
        family = await database.execute(
            select(Patient.id, Patient.display_name)
            .where(
                Patient.tenant_id == session.tenant_id,
                Patient.contact_patient_id == caller,
                Patient.merged_into_id.is_(None),
            )
            .order_by(Patient.created_at)
        )
        for patient_id, on_file in family:
            if names_match(name, on_file):
                return patient_id, on_file
        return None, name.strip()[:200]

    async def add_family_member(
        self, session: Session, state: ConversationState, name: str, *, born: date | None = None
    ) -> UUID | None:
        """The patient an appointment for someone else is booked under: the caller's
        family member of that name, added under the caller's phone when new."""
        caller = state.identity_state.patient_id if state.identity_state.is_verified else None
        if caller is None or not session.writes:
            return None
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            found = await self._booked_for(database, session, caller, name)
            if found is None:
                return caller
            if found[0] is not None:
                return found[0]
            phone = await database.scalar(
                select(Patient.phone).where(
                    Patient.tenant_id == session.tenant_id, Patient.id == caller
                )
            )
            if phone is None:
                return None
            member = Patient(
                tenant_id=session.tenant_id,
                display_name=found[1],
                phone=phone,
                language=state.language[:10],
                contact_patient_id=caller,
                date_of_birth=born,
            )
            database.add(member)
            await database.flush()
            return member.id

    async def rename(
        self, session: Session, state: ConversationState, patient_id: UUID, name: str
    ) -> Literal["renamed", "for_the_team", "not_theirs"]:
        """Put `name` on a patient the caller may rename: a family member they booked for
        (under their number), or their own record when it was made on this call (a name
        misheard as they registered). An established record of their own is not changed
        on a phone call: the team is asked to. Anyone else's: refused."""
        caller = state.identity_state.patient_id if state.identity_state.is_verified else None
        if caller is None or not session.writes:
            return "not_theirs"
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            patient = await database.scalar(
                select(Patient)
                .where(Patient.tenant_id == session.tenant_id, Patient.id == patient_id)
                .with_for_update()
            )
            if patient is None:
                return "not_theirs"
            family = patient.contact_patient_id == caller
            new_on_this_call = patient.id == caller and patient.created_at >= state.created_at
            if patient.id == caller and not new_on_this_call:
                voice = session.channel == "voice"
                await open_ticket(
                    database,
                    session.tenant_id,
                    source="call" if voice else "sms",
                    subject="Name correction",
                    description=f'The caller asked for the name on their record to be "{name}".',
                    priority="normal",
                    patient_id=patient.id,
                    contact=session.contact,
                    call_id=session.conversation_id if voice else None,
                    conversation_id=None if voice else session.conversation_id,
                    author="assistant",
                    dedupe_key=f"name:{session.conversation_id}:{patient.id}",
                )
                return "for_the_team"
            if not (family or new_on_this_call):
                return "not_theirs"
            patient.display_name = name.strip()[:200]
        if patient.id == caller:
            state.caller_name = (name.split() or [state.caller_name or ""])[0]
        return "renamed"

    async def join_waitlist(
        self,
        session: Session,
        state: ConversationState,
        patient_id: UUID,
        earliest: date,
        latest: date,
        provider_id: UUID | None,
        name: str,
        service_id: UUID | None = None,
    ) -> bool:
        """Put the caller, or a family member they named, on the waitlist under the
        number they called from. False without a number to text."""
        if not session.contact or not session.writes:
            return False
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            if not (await load_settings(database, session.tenant_id)).waitlist_enabled:
                return False
            patient = await database.get(Patient, patient_id, with_for_update=True)
            if (
                patient is None
                or patient.tenant_id != session.tenant_id
                or patient.merged_into_id is not None
                or patient.sms_opt_out
                or await database.scalar(
                    select(Patient.id)
                    .where(
                        Patient.tenant_id == session.tenant_id,
                        Patient.phone == session.contact,
                        Patient.sms_opt_out.is_(True),
                    )
                    .limit(1)
                )
            ):
                return False
            if provider_id:
                provider = await database.get(Provider, provider_id)
                if (
                    not provider
                    or provider.tenant_id != session.tenant_id
                    or not provider.is_active
                ):
                    return False
            if service_id:
                service = await database.get(Service, service_id)
                if (
                    not service
                    or service.tenant_id != session.tenant_id
                    or not service.is_active
                    or (
                        provider_id
                        and service.provider_ids
                        and provider_id not in service.provider_ids
                    )
                ):
                    return False
            existing = await database.scalar(
                select(WaitlistEntry.id).where(
                    WaitlistEntry.tenant_id == session.tenant_id,
                    WaitlistEntry.patient_id == patient_id,
                    WaitlistEntry.provider_id.is_not_distinct_from(provider_id),
                    WaitlistEntry.service_id.is_not_distinct_from(service_id),
                    WaitlistEntry.contact == session.contact,
                    WaitlistEntry.earliest == earliest,
                    WaitlistEntry.latest == latest,
                    WaitlistEntry.status.in_(("waiting", "offered")),
                )
            )
            if existing:
                return True
            database.add(
                new_entry(
                    session.tenant_id,
                    patient_id,
                    session.contact,
                    earliest,
                    latest,
                    provider_id=provider_id,
                    service_id=service_id,
                    name=name,
                    language=state.language,
                )
            )
        return True

    async def family_names(self, session: Session, state: ConversationState) -> dict[UUID, str]:
        """The caller's family members on file, by id: whose appointment is whose."""
        caller = state.identity_state.patient_id if state.identity_state.is_verified else None
        if caller is None:
            return {}
        async with self._sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            rows = await database.execute(
                select(Patient.id, Patient.display_name).where(
                    Patient.tenant_id == session.tenant_id, Patient.contact_patient_id == caller
                )
            )
            return {row[0]: row[1] for row in rows}

    @staticmethod
    async def _bind(database: AsyncSession, session: Session, patient_id: UUID) -> None:
        if session.provider_call_id is None:
            await database.execute(
                update(Conversation)
                .where(
                    Conversation.tenant_id == session.tenant_id,
                    Conversation.id == session.conversation_id,
                )
                .values(patient_id=patient_id)
            )
            return
        policy = (await load_settings(database, session.tenant_id)).privacy.caller_verification
        await database.execute(
            update(Call)
            .where(Call.tenant_id == session.tenant_id, Call.id == session.conversation_id)
            .values(
                verified_patient_id=patient_id,
                verification_expires_at=datetime.now(UTC)
                + timedelta(minutes=policy.access_ttl_minutes),
            )
        )

    @staticmethod
    def _remember(state: ConversationState, patient_id: UUID) -> None:
        identity = IdentityState(caller_phone=state.identity_state.caller_phone)
        identity.record_attempt(True, patient_id)
        identity.identifier_type = IdentifierType.PHONE
        state.identity_state = identity
