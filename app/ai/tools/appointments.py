"""Appointment proposals and their confirmation, decided by the server, not the model.

The model may only propose. The server words the question, waits for a plain yes, and
only then writes. A test chat proposes nothing and writes nothing.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.ai.caller_check import appointment_number, names_match
from app.ai.identity import ContactIdentity
from app.ai.memory import first_name
from app.ai.romanize import latin_fold
from app.ai.session import AssistantAuthorizationError, Session
from app.ai.speech_time import spoken_clock, spoken_when
from app.ai.wording import spoken
from app.appointments.availability import AvailabilityService
from app.appointments.commands import (
    BookAppointment,
    CancelAppointment,
    RescheduleAppointment,
    SlotQuery,
    VisitType,
)
from app.appointments.queue import todays_queues
from app.appointments.schemas import Slot
from app.appointments.service import AppointmentService
from app.calendar_sync.service import CalendarService
from app.calls.access import CallPatientAccess, IdentifyPatient, normalize_access_code
from app.conversation.confirmation import confirmation_answer, leans_yes, only_a_no
from app.conversation.for_whom import for_someone_else, only_a_relation, themselves
from app.conversation.manager import ConversationStateManager
from app.conversation.promises import asked_not_chose
from app.conversation.state import (
    AppointmentDraft,
    AppointmentOperation,
    ConfirmationStatus,
    ConversationState,
    FlowStep,
    FlowType,
    IdentifierType,
    IdentityState,
    VerificationStatus,
)
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ApplicationError
from app.notifications.templates import when
from app.settings.industries import SALON_TEMPLATES

Action = Literal["book_appointment", "cancel_appointment", "reschedule_appointment"]


class NoPatientError(ApplicationError):
    """Nobody to book the family member under (the caller's record is gone)."""

    code = "patient_unavailable"
    public_message = (
        "Sorry, I can't do that one from here right now. The front desk can help you with it."
    )


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NoInput(ToolInput):
    pass


# The day around now in which a caller's visit counts as today's.
WAIT_EARLIER = timedelta(hours=6)
WAIT_LATER = timedelta(hours=14)


class AppointmentsInput(ToolInput):
    # "upcoming": appointments still to come; "past": visits that already happened.
    which: Literal["upcoming", "past"] = "upcoming"


# Tries at the name check before the team takes it.
NAME_CHECKS = 3
# Times a new caller's name is read back before it is kept as heard for the team to check.
NAME_READBACKS = 3
# Enough to choose from on a call without reading out a long list.
LISTED_APPOINTMENTS = 5
# Doctors looked at in one check of who is free.
COMPARED_DOCTORS = 15
# Doctors read out at once, and times for each: a longer list is lost on a phone line
# and makes the call long. The others are counted, and offered if the caller asks.
OFFERED_DOCTORS = 3
TIMES_PER_DOCTOR = 2
# Kinds of doctor named in one question, in a clinic with more doctors than are offered.
LISTED_SPECIALTIES = 5


class RegisterInput(ToolInput):
    full_name: str = Field(min_length=2, max_length=120, description="As the person gave it.")
    date_of_birth: date | None = Field(
        default=None, description="Only when the clinic asks for it: as they said it."
    )


def plausible_birth(value: date | None) -> bool:
    """A date someone alive could have been born on."""
    return value is not None and date(1900, 1, 1) <= value <= datetime.now(UTC).date()


def birth_needed(session: Session, value: date | None) -> "Outcome | None":
    """The clinic asks new patients their date of birth, and this one is missing."""
    if session.configuration.scheduling.ask_date_of_birth is not True or plausible_birth(value):
        return None
    if value is None:
        return Outcome(
            status="date_of_birth_needed",
            next="ask_their_date_of_birth_in_one_short_question_then_call_again_with_it",
        )
    return Outcome(
        status="date_of_birth_unclear", next="read_back_the_date_they_said_and_ask_again"
    )


class ConfirmInput(ToolInput):
    full_name: str = Field(
        min_length=2, max_length=120, description="The name on the appointment, as they said it."
    )
    appointment_number: str | None = Field(
        default=None,
        max_length=20,
        description='As they said it ("A-3"). Needed when they call from another phone.',
    )


class AvailabilityInput(ToolInput):
    provider_id: UUID | None = Field(
        default=None, description="Leave out to see which doctors are free."
    )
    # From list_services; sets the slot length. Leave out for the clinic's usual length.
    service_id: UUID | None = None
    visit_type: VisitType | None = Field(
        default=None, description="As the caller said it; follow_up only when they said so."
    )
    moving: bool = Field(default=False, description="New time for an existing appointment.")
    specialty: str | None = Field(
        default=None, max_length=60, description="The kind of doctor needed, as in their 'for'."
    )
    patient_name: str | None = Field(
        default=None,
        max_length=120,
        description=(
            "Only when it is for someone else (their child, a parent): that person's name "
            "as said, such as 'Sita Desai', never 'my mother'. Leave out when it is for them."
        ),
    )
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    around: AwareDatetime | None = Field(
        default=None,
        description="The time they asked for, when they named one ('at 5'): the free "
        "times closest to it come first, before or after.",
    )


# Times looked at on each side of the one they asked for, whatever range was asked.
AROUND = timedelta(hours=2)


def around_query(command: AvailabilityInput) -> SlotQuery:
    """The range asked, widened around the time they named so the nearest free time on
    either side is seen: asked for 5 with a range ending at 5, 5:30 was never found and
    4:30 was offered as the nearest (17 Nov call)."""
    if command.around is None:
        return SlotQuery(starts_at=command.starts_at, ends_at=command.ends_at)
    return SlotQuery(
        starts_at=min(command.starts_at, command.around - AROUND),
        ends_at=max(command.ends_at, command.around + AROUND),
    )


def closest_first(slots: list[Slot], around: datetime | None) -> list[Slot]:
    """Nearest to the time asked first; of two as near, the later one (asked for 5,
    5:30 before 4:30). Without a time asked, as they come (soonest first)."""
    if around is None:
        return slots
    return sorted(
        slots,
        key=lambda slot: (abs((slot.starts_at - around).total_seconds()), slot.starts_at < around),
    )


class BookInput(ToolInput):
    provider_id: UUID
    service_id: UUID | None = None
    starts_at: AwareDatetime
    visit_type: VisitType | None = None
    reason: str = Field(
        default="", max_length=200, description="What the visit is for, in their few words."
    )
    patient_name: str | None = Field(
        default=None,
        max_length=120,
        description=(
            "Only when it is for someone else (their child, a parent): that person's name "
            "as said, such as 'Sita Desai', never 'my mother'. Leave out when it is for them."
        ),
    )
    patient_date_of_birth: date | None = Field(
        default=None,
        description="With patient_name, only when the clinic asks for it: as they said it.",
    )

    still_to_book: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list[str],
        max_length=5,
        description=(
            "When they asked to book several people ('my two brothers'): the names of "
            "those still to book after this one, 'me' for the caller. Empty otherwise."
        ),
    )


class CancelInput(ToolInput):
    appointment_id: UUID


class RescheduleInput(CancelInput):
    starts_at: AwareDatetime


class WaitlistInput(ToolInput):
    service_id: UUID | None = None
    provider_id: UUID | None = Field(default=None, description="Leave out for any doctor.")
    from_date: date = Field(description="The first day they could come.")
    to_date: date = Field(description="The last day they could come.")
    patient_name: str | None = Field(
        default=None,
        max_length=120,
        description="Only for someone else: that person's name as said, never 'my mother'.",
    )


class RenameInput(ToolInput):
    appointment_id: UUID | None = Field(
        default=None,
        description="From list_my_appointments; leave out for the one booked on this call.",
    )
    new_name: str = Field(
        min_length=2, max_length=120, description="The person's own name, as they said it."
    )


def said(session: Session, instant: datetime, timezone: str, language: str) -> str:
    """An appointment time as a receptionist says it on a call; as written in a text."""
    if session.channel == "voice":
        return spoken_when(instant, timezone, language)
    return when(instant, timezone, language)


class Outcome(BaseModel):
    """What a tool tells the model. `say` is server wording the person must hear as is."""

    status: str
    say: str = ""
    next: str = ""
    items: list[dict[str, Any]] = Field(default_factory=lambda: list[dict[str, Any]]())
    # Free times as the server says them; said at once when this was the only lookup,
    # saving the caller the model's second answer (about a second and a half).
    offer: str = ""


def times_offer(
    session: Session, language: str, doctor: object, times: list[str], taken: str = ""
) -> str:
    """One doctor's nearest free times, said by the server on a call: two at most, the
    closest first. `taken`: the time they asked for, said first when it is not free
    (asked for 7, they heard 5:30 or 5 and had to ask again, call 23 Nov). Empty for a
    text (the model's reply can say more there) or when the doctor's name is not known."""
    name = str(doctor or "").strip()
    if session.channel != "voice" or not name or not times:
        return ""
    if len(times) == 1:
        offer = spoken(language, "times_one", provider=name, first=times[0])
    else:
        offer = spoken(language, "times_two", provider=name, first=times[0], second=times[1])
    return spoken(language, "asked_not_free", time=taken) + " " + offer if taken else offer


def asked_time_taken(
    session: Session, command: "AvailabilityInput", first: object, timezone: str, language: str
) -> str:
    """The time they asked for, as said, when the nearest free one is another."""
    if command.around is None or _same_instant(first, command.around.isoformat()):
        return ""
    return said(session, command.around, timezone, language)


@dataclass(frozen=True)
class Direct:
    """A reply the server gives itself, without asking the model."""

    response: str
    tool: str
    needs_staff: bool = False


def _doctors(session: Session) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], (session.directory or {}).get("doctors") or [])


def _doctor_name(session: Session, provider_id: str) -> str:
    return next(
        (str(doctor["name"]) for doctor in _doctors(session) if doctor.get("id") == provider_id),
        "",
    )


def _note_named_doctor(doctors: list[dict[str, Any]], state: ConversationState) -> None:
    """The doctor the caller last named, by first name or surname, however it was heard."""
    if len(doctors) < 2:
        return
    for turn in state.transcript_turns[state.doctor_from_turn :]:
        if turn.speaker != "caller":
            continue
        said = [word for word in latin_fold(turn.text).split() if len(word) > 2]
        for doctor in doctors:
            parts = str(doctor.get("name") or "").replace("Dr.", " ").split()
            if any(names_match(word, part) for word in said for part in parts):
                if state.chosen_doctor != doctor.get("id"):
                    state.doctor_reminded = False
                state.chosen_doctor = str(doctor.get("id"))
                state.doctor_settled = True


_HOURS = (
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
)
_CLOCK = re.compile(
    r"\b(?P<hour>2[0-3]|[01]?\d|" + "|".join(_HOURS) + r")"
    r"(?::(?P<minute>[0-5]\d))?\s*(?P<period>[ap]\.?m\.?)?(?!\w)",
    re.I,
)


def _hour(clock: re.Match[str]) -> int:
    value = clock["hour"]
    return int(value) if value.isdigit() else _HOURS.index(value) + 1


def conflicting_periods(text: str, language: str) -> str | None:
    """Two adjacent readings of the same clock, with no range or correction between."""
    text = text.casefold()
    clocks = [m for m in _CLOCK.finditer(text) if m["period"] or m["minute"]]
    if len(clocks) != 2:
        return None
    first, second = clocks
    if (
        text[first.end() : second.start()].strip(" ,\t")
        or not first["period"]
        or not second["period"]
    ):
        return None
    hour, minute = _hour(first), first["minute"] or "00"
    if (
        first["period"][0] == second["period"][0]
        or not 1 <= hour <= 12
        or hour != _hour(second)
        or minute != (second["minute"] or "00")
    ):
        return None
    morning = time(hour % 12, int(minute))
    evening = morning.replace(hour=morning.hour + 12)
    return spoken(
        language,
        "clarify_period",
        first=spoken_clock(morning, language),
        second=spoken_clock(evening, language),
    )


def _clock_matches(text: str, slots: list[dict[str, Any]], timezone: str) -> list[dict[str, Any]]:
    """Resolve only a single explicit clock against offered instants, never an inferred date."""
    clocks = [m for m in _CLOCK.finditer(text.casefold()) if m["minute"] or m["period"]]
    if len(clocks) != 1:
        return []
    clock = clocks[0]
    hour = _hour(clock)
    if clock["period"]:
        if not 1 <= hour <= 12:
            return []
        hour = hour % 12 + (12 if clock["period"].startswith("p") else 0)
    exact = bool(clock["period"]) or hour == 0 or hour > 12
    matches: list[dict[str, Any]] = []
    for slot in slots:
        try:
            local = datetime.fromisoformat(str(slot.get("starts_at"))).astimezone(
                ZoneInfo(timezone)
            )
        except ValueError:
            continue
        if local.minute == int(clock["minute"] or 0) and (
            local.hour == hour if exact else local.hour % 12 == hour % 12
        ):
            matches.append(slot)
    return matches


def _different_slot(
    state: ConversationState, provider: UUID, starts_at: datetime
) -> Outcome | None:
    chosen = state.chosen_slot
    if chosen and (
        chosen["provider_id"] != str(provider)
        or not _same_instant(chosen["starts_at"], starts_at.isoformat())
    ):
        return Outcome(
            status="different_slot_selected",
            items=[dict(chosen)],
            next="keep_the_chosen_slot_or_ask_about_a_change",
        )
    return None


def _same_instant(given: object, iso: str) -> bool:
    try:
        return datetime.fromisoformat(str(given)) == datetime.fromisoformat(iso)
    except ValueError:
        return False


def _fits(doctor: dict[str, Any], wanted: str) -> bool:
    """Whether a doctor sees patients for the kind of care asked ("skin" for
    "Dermatology, skin"), however it is cased."""
    have, want = str(doctor.get("specialty") or "").casefold(), wanted.casefold().strip()
    return bool(have and want) and (want in have or have in want)


class AppointmentFlow:
    def __init__(
        self,
        uow: UnitOfWork,
        access: CallPatientAccess,
        identity: ContactIdentity,
        calendar: CalendarService | None = None,
    ) -> None:
        self._uow = uow
        self.appointments = AppointmentService(uow, calendar)
        self.availability = AvailabilityService(uow)
        self.access = access
        self.identity = identity

    async def identify(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        """Redeem a code reception gave the caller. Phone calls only."""
        command = IdentifyPatient.model_validate(payload.model_dump())
        identity = state.identity_state
        if session.provider_call_id is None or identity.status == VerificationStatus.FAILED:
            return Outcome(status="denied", next="offer_to_take_a_message")
        if not identity.is_verified:
            if identity.status != VerificationStatus.COLLECTING_IDENTIFIER:
                identity.start_collecting(IdentifierType.ACCESS_CODE)
            identity.status = VerificationStatus.VERIFYING
        patient_id = await self.access.identify(session.call, command.access_code)
        if patient_id is None:
            if identity.is_verified:
                state.clear_patient_context()
                state.identity_state = IdentityState()
            elif identity.status == VerificationStatus.VERIFYING:
                identity.record_attempt(False)
            return Outcome(status="denied", next="offer_to_take_a_message")
        if state.identity_state.patient_id != patient_id or not state.identity_state.is_verified:
            if identity.is_verified:
                state.clear_patient_context()
            if identity.status != VerificationStatus.VERIFYING:
                state.identity_state = IdentityState()
            state.identity_state.record_attempt(True, patient_id)
            state.identity_state.identifier_type = IdentifierType.ACCESS_CODE
        return Outcome(status="identified")

    async def confirm(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        """The caller's check before their appointments are shown or changed (see
        app.ai.caller_check). A few tries per call, then the team takes it."""
        command = ConfirmInput.model_validate(payload.model_dump())
        identity = state.identity_state
        if (
            session.provider_call_id is None
            or not session.configuration.privacy.confirm_callers_by_name
        ):
            return Outcome(status="not_available", next="offer_to_take_a_message")
        if identity.name_checks >= NAME_CHECKS:
            return Outcome(status="too_many_tries", next="offer_to_take_a_message")
        number = None
        if command.appointment_number:
            number = appointment_number(command.appointment_number, state.language)
            if number is None:
                return Outcome(status="unclear_number", next="ask_for_the_appointment_number")
        own_number = identity.is_verified and identity.identifier_type == IdentifierType.PHONE
        if number is None and not own_number:
            return Outcome(
                status="appointment_number_needed", next="ask_for_the_appointment_number"
            )
        found = await self.identity.confirm(session, state, command.full_name, number)
        if found is None:
            identity.name_checks += 1
            if identity.name_checks >= NAME_CHECKS:
                return Outcome(status="not_matched", next="offer_to_take_a_message")
            return Outcome(status="not_matched", next="ask_them_to_check_the_name_or_number")
        patient_id, on_file = found
        confirmed = IdentityState(
            caller_phone=identity.caller_phone, name_checks=identity.name_checks
        )
        confirmed.record_attempt(True, patient_id)
        confirmed.identifier_type = IdentifierType.CONFIRMED
        if identity.is_verified and identity.patient_id != patient_id:
            state.clear_patient_context()
        state.identity_state = confirmed
        state.caller_name = first_name(on_file) or ""
        # What is remembered about the caller is reloaded for the confirmed patient.
        state.caller_history = None
        return Outcome(status="confirmed", next="carry_on_with_what_they_asked")

    async def register(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        command = RegisterInput.model_validate(payload.model_dump())
        identity = state.identity_state
        if identity.is_verified:
            return Outcome(status="already_known")
        if not session.writes:
            return Outcome(status="test_mode", say=spoken(state.language, "test_mode"))
        if not session.contact:
            # No number to file the person under, such as a withheld caller ID.
            return Outcome(status="cannot_register", next="offer_to_take_a_message")
        needed = birth_needed(session, command.date_of_birth)
        if needed is not None:
            return needed
        identity.pending_birth = command.date_of_birth
        if session.channel != "voice":
            # Typed, so it is as they wrote it.
            return await self._register(session, state, command.full_name)
        if identity.name_readbacks >= NAME_READBACKS:
            # Still not right after reading it back three times: kept as heard, and
            # the team checks the spelling with them.
            return await self._register(session, state, command.full_name, unsure=True)
        # Heard on a phone line, a name is easily misheard ("With browser" for "Kit
        # Balsar"). The server reads it back and registers it on a yes (before_turn).
        identity.pending_name = command.full_name.strip()
        identity.name_readbacks += 1
        return Outcome(
            status="name_read_back",
            say=spoken(state.language, "name_check", name=identity.pending_name),
        )

    async def _register(
        self, session: Session, state: ConversationState, name: str, *, unsure: bool = False
    ) -> Outcome:
        born = state.identity_state.pending_birth
        if not await self.identity.register(session, state, name, unsure=unsure, born=born):
            return Outcome(status="cannot_register", next="offer_to_take_a_message")
        state.caller_name = first_name(name) or ""
        if unsure:
            return Outcome(
                status="registered",
                next="say_the_team_will_check_the_spelling_then_carry_on",
            )
        return Outcome(status="registered")

    async def _name_answer(
        self, state: ConversationState, session: Session, utterance: str, answer: bool | None
    ) -> Direct | None:
        """The caller's answer to their name read back. A yes registers it and the model
        carries on; a bare no asks for it another way; a correction goes to the model,
        which calls register_patient again."""
        identity = state.identity_state
        name, identity.pending_name = identity.pending_name or "", None
        if answer is True:
            result = await self._register(session, state, name)
            if result.status != "registered":
                return Direct(spoken(state.language, "staff_will_call"), "register_patient")
            return None
        if not only_a_no(utterance):
            return None
        if identity.name_readbacks >= NAME_READBACKS:
            await self._register(session, state, name, unsure=True)
            return Direct(spoken(state.language, "name_noted"), "register_patient")
        # First letter by letter (English letters do, in any language), then each part
        # slowly with a word for the hard letters.
        key = "name_spell" if identity.name_readbacks == 1 else "name_slowly"
        return Direct(spoken(state.language, key), "register_patient")

    async def slots(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        command = AvailabilityInput.model_validate(payload.model_dump())
        salon = session.configuration.business_type in SALON_TEMPLATES
        if command.visit_type is not None:
            state.visit_type = command.visit_type
        if (
            command.patient_name
            and not command.moving
            and not only_a_relation(command.patient_name, state.language)
        ):
            # "माता जी" is who they are, not a name: the name is asked before booking.
            state.booking_for = command.patient_name.strip()
        # The model may leave out `moving` after listing what they have booked.
        moving = command.moving or (
            not salon and state.listed_own_appointments and command.visit_type is None
        )
        if not moving:
            if salon and command.service_id is None:
                return Outcome(status="service_required", next="ask_which_configured_service")
            asked = await self._ask_visit_type_first(session, state)
            if asked is not None:
                return asked
        doctors = _doctors(session)
        _note_named_doctor(doctors, state)
        provider_id = command.provider_id
        undecided = len(doctors) > 1 and not state.doctor_settled and state.chosen_doctor is None
        if not moving and undecided and (not salon or provider_id is None):
            # Several doctors and the caller has not chosen: on 30 Oct the model took the
            # first one without a word. Who is free comes first, then the caller picks.
            state.doctor_settled = True
            return await self._free_doctors(session, state, command, doctors)
        if provider_id is None:
            chosen = state.chosen_doctor or (
                str(doctors[0].get("id")) if len(doctors) == 1 else None
            )
            if chosen is None:
                # No preference: the nearest times across the doctors.
                return await self._free_doctors(session, state, command, doctors)
            provider_id = UUID(chosen)
        kept = self._keep_their_doctor(session, state, provider_id)
        if kept is not None:
            return kept
        query = around_query(command)
        state.active_flow_state.transition(FlowStep.CHECKING_AVAILABILITY)
        slots = closest_first(
            await self.availability.slots(
                session.request(state), provider_id, query, command.service_id
            ),
            command.around,
        )
        timezone = session.configuration.clinic.timezone
        items = [
            {
                "provider_id": str(provider_id),
                "doctor": _doctor_name(session, str(provider_id)),
                # Said for the model, which got the clock wrong converting it itself
                # (6:15 pm as "पौने छह", a quarter to six).
                "when": said(session, slot.starts_at, timezone, state.language),
                **slot.model_dump(mode="json"),
            }
            for slot in slots[: 2 if session.channel == "voice" else 6]
        ]
        state.active_flow_state.offered_slots = items
        state.active_flow_state.transition(FlowStep.OFFERING_SLOTS)
        offer = (
            times_offer(
                session,
                state.language,
                items[0]["doctor"],
                [str(item["when"]) for item in items[:2]],
                asked_time_taken(session, command, items[0]["starts_at"], timezone, state.language),
            )
            if items
            else ""
        )
        return Outcome(status="available" if items else "no_availability", items=items, offer=offer)

    async def _ask_visit_type_first(
        self, session: Session, state: ConversationState
    ) -> Outcome | None:
        """A new booking starts with what kind of visit it is: a first visit, a follow-up
        or something else. It decides the service and, for a follow-up, the doctor.
        Asked once; if it is still not known, the booking goes on without it."""
        if (
            session.configuration.business_type in SALON_TEMPLATES
            or state.visit_type is not None
            or state.visit_type_asked
        ):
            return None
        state.visit_type_asked = True
        last = await self._last_visit(session, state)
        return Outcome(
            status="ask_visit_type",
            next="ask_if_first_visit_follow_up_or_other_then_check_again_with_visit_type",
            items=[last] if last else [],
        )

    async def _last_visit(
        self, session: Session, state: ConversationState
    ) -> dict[str, Any] | None:
        """The patient's last visit, when the caller may hear about their appointments:
        the caller's own, or that of the family member they are booking for."""
        if self._must_be_known(session, state, managing=True) is not None:
            return None
        patient_id = state.identity_state.patient_id
        if state.booking_for:
            found = await self.identity.booked_for(session, state, state.booking_for)
            if found is not None:
                if found[0] is None:
                    return {"earlier_visits": False}
                patient_id = found[0]
        elif any(
            turn.speaker == "caller" and for_someone_else(turn.text, state.language)
            for turn in state.transcript_turns[state.doctor_from_turn :]
        ):
            # For someone not named yet: the caller's own visits are not theirs.
            return None
        try:
            rows = await self.appointments.list(
                session.request(state),
                1,
                0,
                # Seen, or not marked either way; one they did not come to is not a visit.
                status=("booked", "completed"),
                patient_id=patient_id,
                starts_to=datetime.now(UTC),
                newest_first=True,
            )
        except ApplicationError:
            return None
        if not rows:
            return {"earlier_visits": False}
        row = rows[0]
        timezone = session.configuration.clinic.timezone
        return {
            "last_visit": said(session, row.starts_at, timezone, state.language),
            "provider_id": str(row.provider_id),
            "doctor": row.provider_name or "",
            "service": row.service_name or "",
        }

    async def _free_doctors(
        self,
        session: Session,
        state: ConversationState,
        command: AvailabilityInput,
        doctors: list[dict[str, Any]],
    ) -> Outcome:
        """Which doctors can see the person in the range asked, with their nearest times:
        the caller chooses from those, not from a list of names. Kept short for a phone
        line: at most three doctors with two times each, the rest only counted."""
        pool = [doctor for doctor in doctors if doctor.get("id")]
        if not pool:
            return Outcome(status="doctor_needed", next="list_providers_then_check_again")
        salon = session.configuration.business_type in SALON_TEMPLATES
        if salon and command.service_id:
            services = cast(list[dict[str, Any]], (session.directory or {}).get("services") or [])
            allowed = next(
                (
                    item.get("only_doctor_ids")
                    for item in services
                    if item.get("id") == str(command.service_id)
                ),
                None,
            )
            if allowed:
                pool = [doctor for doctor in pool if doctor["id"] in allowed]
        last = None
        if state.visit_type == "follow_up":
            last = ((await self._last_visit(session, state)) or {}).get("provider_id")
        if command.specialty:
            fitting = [
                doctor
                for doctor in pool
                if _fits(doctor, command.specialty) or str(doctor["id"]) == last
            ]
            pool = fitting or pool
        elif not salon and last is None and len(pool) > OFFERED_DOCTORS:
            kinds = list(
                dict.fromkeys(
                    str(doctor.get("specialty") or "").strip()
                    for doctor in pool
                    if str(doctor.get("specialty") or "").strip()
                )
            )
            if len(kinds) > 1:
                # Many doctors who see different things: what they need comes first, so
                # the caller hears two or three names and not the whole list.
                return Outcome(
                    status="ask_what_kind_of_doctor",
                    next="ask_what_kind_of_doctor_or_use_the_reason_then_check_with_specialty",
                    items=[{"for": kind} for kind in kinds[:LISTED_SPECIALTIES]],
                )
        # The doctor they saw last is always looked at.
        pool.sort(key=lambda doctor: str(doctor["id"]) != last)
        compared = pool[:COMPARED_DOCTORS]
        query = around_query(command)
        state.active_flow_state.transition(FlowStep.CHECKING_AVAILABILITY)
        found = await self.availability.slots_for_each(
            session.request(state),
            [UUID(str(doctor["id"])) for doctor in compared],
            query,
            command.service_id,
        )
        timezone = session.configuration.clinic.timezone
        free: list[dict[str, Any]] = []
        for doctor in compared:
            provider_id = str(doctor["id"])
            slots = closest_first(found.get(UUID(provider_id), []), command.around)
            slots = slots[:TIMES_PER_DOCTOR]
            if not slots:
                continue
            item: dict[str, Any] = {
                "provider_id": provider_id,
                "doctor": doctor.get("name"),
                "for": doctor.get("specialty") or None,
                # Which of the clinic's places, when it has more than one.
                "where": doctor.get("location") or None,
                "free": [
                    {
                        "when": said(session, slot.starts_at, timezone, state.language),
                        **slot.model_dump(mode="json"),
                    }
                    for slot in slots
                ],
            }
            if provider_id == last:
                item["saw_them_last"] = True
            free.append(item)
        # The doctor they saw last first, then whoever is free soonest.
        free.sort(key=lambda item: (not item.get("saw_them_last"), item["free"][0]["starts_at"]))
        offered, more = free[:OFFERED_DOCTORS], len(free) - OFFERED_DOCTORS
        state.active_flow_state.offered_slots = sorted(
            (
                {"provider_id": item["provider_id"], "doctor": item["doctor"], **time}
                for item in offered
                for time in item["free"]
            ),
            key=lambda slot: str(slot["starts_at"]),
        )
        state.active_flow_state.transition(FlowStep.OFFERING_SLOTS)
        items = offered + ([{"more_doctors_free": more}] if more > 0 else [])
        if not offered:
            return Outcome(
                status="no_availability", next="offer_other_days_or_a_message_for_the_team"
            )
        if len(offered) == 1:
            only = offered[0]
            return Outcome(
                status="available",
                next="offer_their_times_and_say_which_doctor",
                items=items,
                offer=times_offer(
                    session,
                    state.language,
                    only["doctor"],
                    [str(time["when"]) for time in only["free"][:2]],
                    asked_time_taken(
                        session, command, only["free"][0]["starts_at"], timezone, state.language
                    ),
                ),
            )
        return Outcome(
            status="doctors_available",
            next=(
                "ask_if_they_want_the_doctor_they_saw_last"
                if offered[0].get("saw_them_last")
                else "say_which_doctors_are_free_and_ask_which_one_they_want"
            ),
            items=items,
        )

    @staticmethod
    def _keep_their_doctor(
        session: Session, state: ConversationState, provider_id: UUID
    ) -> Outcome | None:
        """The doctor they asked for stays: on 30 Oct times came from whichever doctor the
        model looked at next. Reminded once; if it goes on, it has told them why."""
        chosen = state.chosen_doctor
        if chosen is None or chosen == str(provider_id) or state.doctor_reminded:
            return None
        state.doctor_reminded = True
        return Outcome(
            status="they_chose_another_doctor",
            next="check_that_doctor_or_ask_them_before_changing",
            items=[{"provider_id": chosen, "doctor": _doctor_name(session, chosen)}],
        )

    async def list_appointments(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        refused = self._must_be_known(session, state, managing=True)
        if refused is not None:
            return refused
        which = payload.which if isinstance(payload, AppointmentsInput) else "upcoming"
        now = datetime.now(UTC)
        if which == "past":
            rows = await self.appointments.list(
                session.request(state), LISTED_APPOINTMENTS, 0, starts_to=now, newest_first=True
            )
        else:
            rows = await self.appointments.list(
                session.request(state),
                LISTED_APPOINTMENTS,
                0,
                status="booked",
                starts_from=now,
            )
        timezone = session.configuration.clinic.timezone
        if which == "upcoming" and rows:
            state.listed_own_appointments = True
        family = (
            await self.identity.family_names(session, state)
            if any(row.patient_id != state.identity_state.patient_id for row in rows)
            else {}
        )
        return Outcome(
            status="appointments" if rows else f"no_{which}_appointments",
            items=[
                {
                    "appointment_id": str(row.id),
                    # What the caller may quote ("my appointment A-1042").
                    "number": row.reference,
                    "provider_id": str(row.provider_id),
                    "doctor": row.provider_name or "",
                    "service": row.service_name or "",
                    **(
                        {"service_id": str(row.service_id)}
                        if row.service_id and session.configuration.business_type in SALON_TEMPLATES
                        else {}
                    ),
                    # Said the way a receptionist says it; starts_at is for the tools.
                    "when": said(session, row.starts_at, timezone, state.language),
                    "starts_at": row.starts_at.isoformat(),
                    "status": row.status,
                    # A family member's appointment; their own has no "for".
                    **({"for": family[row.patient_id]} if row.patient_id in family else {}),
                }
                for row in rows
            ],
        )

    @staticmethod
    def _must_be_known(
        session: Session, state: ConversationState, *, managing: bool
    ) -> Outcome | None:
        """Why this person may not go on, if they may not."""
        identity = state.identity_state
        on_call = session.channel == "voice"
        confirmable = on_call and session.configuration.privacy.confirm_callers_by_name
        if not identity.is_verified:
            if managing and confirmable:
                # Someone else's phone, or a number the clinic does not know: the
                # appointment number and the name on it.
                return Outcome(
                    status="confirm_identity",
                    next="ask_for_the_appointment_number_and_name_then_confirm_identity",
                )
            if session.contact:
                return Outcome(
                    status="identity_required", next="ask_full_name_then_register_patient"
                )
            return Outcome(status="identity_required", next="offer_to_take_a_message")
        if (
            managing
            and on_call
            and identity.identifier_type == IdentifierType.PHONE
            and not session.configuration.privacy.known_number_can_manage
        ):
            # A caller's number can be faked, so on a call the clinic may want more than
            # a matching number before existing appointments are shown or changed. A
            # text message is different: the answer only reaches the patient's own phone.
            if confirmable:
                return Outcome(
                    status="confirm_identity",
                    next="ask_for_the_name_on_the_appointment_then_confirm_identity",
                )
            return Outcome(status="staff_only", next="offer_to_take_a_message_or_ask_for_code")
        return None

    async def propose(
        self, session: Session, state: ConversationState, action: Action, payload: BaseModel
    ) -> BaseModel:
        if not session.writes:
            return Outcome(status="test_mode", say=spoken(state.language, "test_mode"))
        refused = self._must_be_known(session, state, managing=action != "book_appointment")
        if refused is not None:
            return refused
        if action == "book_appointment" and asked_not_chose(
            state.last_caller_utterance or "", state.active_flow_state.offered_slots
        ):
            return Outcome(status="no_time_chosen", next="answer_them_then_ask_which_time")
        for_whom: str | None = None
        beneficiary: UUID | None = None
        if action == "book_appointment":
            booking = BookInput.model_validate(payload.model_dump())
            if mismatch := _different_slot(state, booking.provider_id, booking.starts_at):
                return mismatch
            asked = self._ask_who_it_is_for(state, booking)
            if asked is not None:
                return asked
            named = (booking.patient_name or state.booking_for or "").strip()
            if named and themselves(named):
                named = state.booking_for = ""
            if named:
                state.booking_for = named
                found = await self.identity.booked_for(session, state, named)
                # None: the name is the caller's own.
                for_whom = found[1] if found is not None else None
                beneficiary = found[0] if found else None
                # Someone new to the clinic: their date of birth, when it asks for it.
                if found is not None and found[0] is None:
                    needed = birth_needed(session, booking.patient_date_of_birth)
                    if needed is not None:
                        return needed
            # The one being booked now is not still to book.
            state.still_to_book = [
                person.strip()
                for person in booking.still_to_book
                if person.strip()
                and not (named and names_match(person, named))
                and not (not named and themselves(person))
            ]
        request = session.request(state)
        params = payload.model_dump(mode="json")
        provider_id: UUID
        if action == "book_appointment":
            booking = BookInput.model_validate(payload.model_dump())
            if (
                session.configuration.business_type in SALON_TEMPLATES
                and booking.service_id is None
            ):
                return Outcome(status="service_required", next="ask_which_configured_service")
            provider_id = booking.provider_id
            if booking.visit_type is not None:
                state.visit_type = booking.visit_type
            asked = await self._ask_visit_type_first(session, state)
            if asked is not None:
                return asked
            params.pop("still_to_book", None)
            params["visit_type"] = state.visit_type
            params["reason"] = booking.reason.strip() or None
            if (
                for_whom
                and not beneficiary
                and any(
                    rule.service_id == booking.service_id
                    and rule.prior_service_id != booking.service_id
                    for rule in session.configuration.scheduling.requirements
                )
            ):
                return Outcome(
                    status="service_requirement", next="ask_staff_to_verify_prerequisites"
                )
            # Reuse domain availability validation. A fresh slot check still occurs on commit.
            slots = await self.availability.slots(
                request,
                provider_id,
                SlotQuery(
                    starts_at=booking.starts_at, ends_at=booking.starts_at + timedelta(days=1)
                ),
                booking.service_id,
                beneficiary=beneficiary,
            )
            selected = next((slot for slot in slots if slot.starts_at == booking.starts_at), None)
            if selected is None:
                state.chosen_slot = None
                state.active_flow_state.offered_slots.clear()
                return Outcome(status="slot_unavailable", next="check_availability_again")
            params["patient_id"] = str(request.patient_id)
            # Added or found among their family on the yes (before_turn).
            params["patient_name"] = for_whom
            if not for_whom:
                params.pop("patient_date_of_birth", None)
            state.appointment_draft = AppointmentDraft(
                provider_id=provider_id,
                start_time=selected.starts_at,
                end_time=selected.service_ends_at or selected.ends_at,
            )
            state.active_flow_state.flow_type = FlowType.APPOINTMENT_BOOKING
            provider, timezone = await self._provider(session, state, provider_id)
            offer = spoken(
                state.language,
                "book_offer_for" if for_whom else "book_offer",
                time=said(session, selected.starts_at, timezone, state.language),
                provider=provider,
                name=for_whom,
            )
        else:
            appointment_id = UUID(str(params["appointment_id"]))
            row = await self.appointments.get(
                request, appointment_id, check_change=action == "reschedule_appointment"
            )
            if row.status != "booked" or row.starts_at <= datetime.now(UTC):
                return Outcome(status="appointment_unavailable", next="offer_to_take_a_message")
            params["expected_version"] = row.version
            provider_id = row.provider_id
            provider, timezone = await self._provider(session, state, provider_id)
            if action == "cancel_appointment":
                state.active_flow_state.flow_type = FlowType.APPOINTMENT_CANCEL
                offer = spoken(
                    state.language,
                    "cancel_offer",
                    time=said(session, row.starts_at, timezone, state.language),
                    provider=provider,
                )
            else:
                change = RescheduleInput.model_validate(payload.model_dump())
                if mismatch := _different_slot(state, provider_id, change.starts_at):
                    return mismatch
                if change.starts_at == row.starts_at:
                    # Its own time is taken by itself: "keep 5:30, only change the name"
                    # came back as "5:30 has another appointment" (call 23 Nov).
                    return Outcome(
                        status="already_at_that_time",
                        next="nothing_to_move; for a different name on it use change_patient_name",
                    )
                slots = await self.availability.slots(
                    request,
                    provider_id,
                    SlotQuery(
                        starts_at=change.starts_at, ends_at=change.starts_at + timedelta(days=1)
                    ),
                    row.service_id,
                    moving=row.id,
                )
                if not any(slot.starts_at == change.starts_at for slot in slots):
                    return Outcome(status="slot_unavailable", next="check_availability_again")
                state.active_flow_state.flow_type = FlowType.APPOINTMENT_RESCHEDULE
                offer = spoken(
                    state.language,
                    "move_offer",
                    old=said(session, row.starts_at, timezone, state.language),
                    new=said(session, change.starts_at, timezone, state.language),
                    provider=provider,
                )
        # The actual provider name; nobody is asked to confirm an opaque ID.
        summary = spoken(state.language, "confirm", provider=provider, offer=offer)
        state.appointment_operation = AppointmentOperation(
            action=action,
            params=params,
            key=str(uuid4()),
            summary=summary,
            provider_name=provider,
            timezone=timezone,
        )
        state.confirmation_state.request(
            action, params, summary, state.confirmation_timeout_seconds
        )
        # The newest question is the one the caller answers.
        state.safety_state.transfer_offered = False
        state.active_flow_state.transition(FlowStep.AWAITING_CONFIRMATION)
        state.active_intent = action
        return Outcome(status="confirmation_required", say=summary)

    async def join_waitlist(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        """No time suits: they wait for one, and a cancelled one is texted to them."""
        if not session.configuration.waitlist_enabled:
            return Outcome(status="not_available", next="offer_to_take_a_message")
        command = WaitlistInput.model_validate(payload.model_dump())
        if session.configuration.business_type in SALON_TEMPLATES and not command.service_id:
            return Outcome(status="service_required", next="ask_which_configured_service")
        if not session.writes:
            return Outcome(status="test_mode", say=spoken(state.language, "test_mode"))
        refused = self._must_be_known(session, state, managing=False)
        if refused is not None:
            return refused
        today = datetime.now(ZoneInfo(session.configuration.clinic.timezone)).date()
        earliest = max(command.from_date, today)
        latest = min(max(command.to_date, earliest), earliest + timedelta(days=90))
        caller = state.identity_state.patient_id
        if caller is None:
            return Outcome(status="identity_required", next="ask_their_name_then_register_them")
        named = (command.patient_name or "").strip()
        patient_id = caller
        if named and not themselves(named):
            if only_a_relation(named, state.language):
                return Outcome(status="patient_name_needed", next="ask_the_persons_own_name")
            member = await self.identity.add_family_member(session, state, named)
            if member is None:
                return Outcome(status="cannot_join", next="offer_to_take_a_message")
            patient_id = member
        joined = await self.identity.join_waitlist(
            session,
            state,
            patient_id,
            earliest,
            latest,
            command.provider_id,
            named,
            command.service_id,
        )
        if not joined:
            return Outcome(status="cannot_join", next="offer_to_take_a_message")
        return Outcome(
            status="on_waiting_list",
            next="tell_them_they_will_get_a_text_if_a_time_opens_between_those_dates",
            items=[{"from": earliest.isoformat(), "to": latest.isoformat()}],
        )

    async def wait_status(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        """Their (or their family's) visit today: patients to be seen first and how late
        the doctor is running. Counts only: nobody else's name or time."""
        refused = self._must_be_known(session, state, managing=True)
        if refused is not None:
            return refused
        now = datetime.now(UTC)
        request = session.request(state)
        rows = await self.appointments.list(
            request,
            LISTED_APPOINTMENTS,
            0,
            status="booked",
            starts_from=now - WAIT_EARLIER,
            starts_to=now + WAIT_LATER,
        )
        # Not yet over: the one they are waiting for or coming to.
        mine = [row for row in rows if row.ends_at > now]
        if not mine:
            return Outcome(status="no_visit_today", next="offer_to_check_their_appointments")
        row = mine[0]
        async with self._uow.transaction(request) as tx:
            queues = await todays_queues(tx, session.tenant_id, now, row.provider_id)
            entity = await tx.appointments.get(row.id)
        queue = queues.get(row.provider_id)
        if queue is None or entity is None:
            return Outcome(status="no_visit_today", next="offer_to_check_their_appointments")
        timezone = session.configuration.clinic.timezone
        return Outcome(
            status="wait_status",
            next="tell_them_kindly_in_one_or_two_short_sentences_never_promise_an_exact_time",
            items=[
                {
                    "doctor": row.provider_name or "",
                    "when": said(session, row.starts_at, timezone, state.language),
                    "arrived": entity.arrived_at is not None,
                    "patients_before_them": queue.ahead_of(entity),
                    "doctor_running_late_minutes": queue.running_late(now),
                }
            ],
        )

    async def rename(
        self, session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        """Put the right name on an appointment: a family member's name given after
        booking, or a name that was misheard. Never a new booking or a move."""
        command = RenameInput.model_validate(payload.model_dump())
        if not session.writes:
            return Outcome(status="test_mode", say=spoken(state.language, "test_mode"))
        name = " ".join(command.new_name.split())
        if only_a_relation(name, state.language) or themselves(name):
            return Outcome(status="name_needed", next="ask_for_their_own_name_then_try_again")
        chosen = command.appointment_id or (
            UUID(state.booked_this_call[-1]) if state.booked_this_call else None
        )
        # One booked on this call needs no more than booking did; an older one is
        # managed, and asks what managing asks.
        booked_now = chosen is not None and str(chosen) in state.booked_this_call
        refused = self._must_be_known(session, state, managing=not booked_now)
        if refused is not None:
            return refused
        if chosen is None:
            return Outcome(
                status="appointment_needed",
                next="list_my_appointments_then_change_patient_name_with_its_appointment_id",
            )
        request = session.request(state)
        try:
            row = await self.appointments.get(request, chosen)
        except ApplicationError:
            return Outcome(status="appointment_unavailable", next="list_my_appointments")
        if row.status != "booked":
            return Outcome(status="appointment_unavailable", next="list_my_appointments")
        done = await self.identity.rename(session, state, row.patient_id, name)
        if done == "not_theirs":
            return Outcome(status="not_allowed", next="offer_to_take_a_message_for_the_team")
        _, timezone = await self._provider(session, state, row.provider_id)
        when = said(session, row.starts_at, timezone, state.language)
        if done == "for_the_team":
            return Outcome(status="passed_to_team", say=spoken(state.language, "name_for_team"))
        state.booking_for = None
        return Outcome(
            status="name_changed",
            say=spoken(state.language, "name_changed", time=when, name=name),
        )

    @staticmethod
    def _ask_who_it_is_for(state: ConversationState, booking: BookInput) -> Outcome | None:
        """A booking in the caller's own name after they spoke of someone else ("for my
        mother") is asked about once; a relation without a name ("my mother") is asked
        for the name."""
        named = (booking.patient_name or state.booking_for or "").strip()
        if named and only_a_relation(named, state.language):
            state.booking_for = None
            return Outcome(
                status="patient_name_needed",
                next="ask_the_name_of_the_person_it_is_for_then_book_again_with_patient_name",
            )
        if named or state.asked_who_for:
            return None
        spoke_of_others = any(
            turn.speaker == "caller" and for_someone_else(turn.text, state.language)
            for turn in state.transcript_turns[state.doctor_from_turn :]
        )
        if not spoke_of_others:
            return None
        state.asked_who_for = True
        return Outcome(
            status="ask_who_it_is_for",
            next="ask_if_it_is_for_them_or_for_whom_then_book_again_with_patient_name_if_not",
        )

    async def _provider(
        self, session: Session, state: ConversationState, provider_id: UUID
    ) -> tuple[str, str]:
        async with self._uow.transaction(session.request(state)) as tx:
            name = (await tx.providers.display_names({provider_id})).get(provider_id, "")
            return name, await tx.schedule.timezone(provider_id) or "UTC"

    async def before_turn(
        self,
        session: Session,
        state: ConversationState,
        utterance: str,
        answer: bool | None = None,
    ) -> Direct | None:
        """Answer without the model: a reception code, or yes/no to a pending question.

        `answer` is the reply already read as yes or no (by the rules, or the quicker
        model when the rules could not tell); without it the rules read it here.
        """
        if answer is None:
            answer = confirmation_answer(utterance, state.language)
        code = normalize_access_code(utterance.strip())
        if (
            re.fullmatch(r"[0-9]{8}", code)
            and session.provider_call_id is not None
            and "identify_patient" in session.allowed_tools
        ):
            result = Outcome.model_validate(
                (
                    await self.identify(session, state, IdentifyPatient(access_code=code))
                ).model_dump()
            )
            state.last_caller_utterance = "[call access code]"
            return Direct(
                spoken(
                    state.language,
                    "identified" if result.status == "identified" else "access_denied",
                ),
                "identify_patient",
            )
        if state.identity_state.pending_name is not None:
            return await self._name_answer(state, session, utterance, answer)
        operation = state.appointment_operation
        if operation is not None and operation.action not in session.allowed_tools:
            raise AssistantAuthorizationError("Appointment action is not authorized")
        if operation is None or operation.status in {"completed", "failed"}:
            if answer is False:
                state.chosen_slot = None
            elif not state.reply_cut_off and not state.safety_state.transfer_offered:
                # A bare yes to two times selects neither. Match only a unique spoken option.
                selection = state.last_agent_response if answer else utterance
                matches = [
                    slot
                    for slot in state.active_flow_state.offered_slots
                    if slot.get("when")
                    and slot.get("provider_id")
                    and slot.get("starts_at")
                    and str(slot["when"]).casefold() in (selection or "").casefold()
                ]
                if not matches and selection and state.active_flow_state.offered_slots:
                    matches = _clock_matches(
                        selection,
                        state.active_flow_state.offered_slots,
                        session.configuration.clinic.timezone,
                    )
                if (
                    len(matches) == 1
                    and matches[0].get("provider_id")
                    and matches[0].get("when")
                    and (answer or "?" not in utterance)
                ):
                    state.chosen_slot = {
                        key: str(matches[0][key]) for key in ("provider_id", "starts_at", "when")
                    }
            return None
        confirmation = state.confirmation_state
        if operation.status != "executing":
            valid = (
                confirmation.status
                in {ConfirmationStatus.AWAITING_CONFIRMATION, ConfirmationStatus.CONFIRMED}
                and confirmation.expires_at is not None
                and confirmation.expires_at > datetime.now(UTC)
                and confirmation.action == operation.action
                and confirmation.action_params == operation.params
            )
            if valid and answer is True and state.reply_cut_off:
                # Allow one full, new readback. Missing marks cannot prove consent.
                if operation.repeated_readback:
                    state.appointment_operation = None
                    state.chosen_slot = None
                    confirmation.reset()
                    state.active_flow_state.transition(FlowStep.COLLECTING_DETAILS)
                    return Direct(
                        spoken(state.language, "unavailable"), operation.action, needs_staff=True
                    )
                operation.repeated_readback = True
                confirmation.request(
                    operation.action,
                    operation.params,
                    operation.summary,
                    state.confirmation_timeout_seconds,
                )
                return Direct(operation.summary, operation.action)
            if valid and answer is None and not operation.asked_again and leans_yes(utterance):
                # It sounded like a yes but was not clear. Dropping the offer would have
                # the model make it again in the same words (17 Nov: four times), so the
                # server asks once more, plainly, and keeps it.
                operation.asked_again = True
                return Direct(spoken(state.language, "confirm_unclear"), operation.action)
            if not valid or answer is not True:
                # Revisions and interruptions discard the old proposal, even after a previous yes.
                state.appointment_operation = None
                state.chosen_slot = None
                confirmation.reset()
                state.active_flow_state.transition(FlowStep.COLLECTING_DETAILS)
                if answer is False and only_a_no(utterance):
                    return Direct(spoken(state.language, "discarded"), operation.action)
                # "No, half past ten": what they want instead goes to the model.
                return None
            operation.status = "executing"
            state.active_flow_state.transition(FlowStep.EXECUTING)
        # Resuming an interrupted operation uses exactly the same server key and arguments.
        request = session.request(state)
        params = operation.params.copy()
        for_whom = None
        try:
            if operation.action == "book_appointment":
                for_whom = params.pop("patient_name", None)
                born = params.pop("patient_date_of_birth", None)
                if for_whom:
                    member = await self.identity.add_family_member(
                        session,
                        state,
                        str(for_whom),
                        born=date.fromisoformat(born) if born else None,
                    )
                    if member is None:
                        raise NoPatientError()
                    params["patient_id"] = str(member)
                result = await self.appointments.book(
                    request, BookAppointment.model_validate(params), operation.key
                )
                key = "booked_for" if for_whom else "booked"
            elif operation.action == "cancel_appointment":
                identity = UUID(str(params.pop("appointment_id")))
                result = await self.appointments.cancel(
                    request, identity, CancelAppointment.model_validate(params), operation.key
                )
                key = "cancelled"
            else:
                identity = UUID(str(params.pop("appointment_id")))
                result = await self.appointments.reschedule(
                    request, identity, RescheduleAppointment.model_validate(params), operation.key
                )
                key = "moved"
            # The proposal already read these. Only older, restored operations need a lookup.
            provider, timezone = operation.provider_name, operation.timezone
            if timezone is None:
                provider, timezone = await self._provider(session, state, result.provider_id)
            following = (
                state.still_to_book[0]
                if operation.action == "book_appointment" and state.still_to_book
                else None
            )
            message = spoken(
                state.language,
                f"{key}_short" if following else key,
                time=said(session, result.starts_at, timezone, state.language),
                reference=result.reference,
                name=for_whom if operation.action == "book_appointment" else None,
            )
            if following:
                # 18 Nov: two brothers asked for; after the first the server said
                # "anything else?" and the caller had to remind it of the second.
                you = themselves(following)
                message += " " + spoken(
                    state.language,
                    "next_booking",
                    next=(state.caller_name or spoken(state.language, "you_for"))
                    if you
                    else following,
                    provider=provider,
                )
        except ApplicationError as error:
            operation.status = "failed"
            state.chosen_slot = None
            state.active_flow_state.offered_slots.clear()
            confirmation.reset()
            state.active_flow_state.transition(FlowStep.FAILED)
            localized = {
                "slot_unavailable": "slot_unavailable",
                "past_time": "slot_unavailable",
                "stale_appointment": "appointment_unavailable",
                "appointment_state_conflict": "appointment_unavailable",
                "too_late_to_change": "appointment_unavailable",
                "not_this_doctor": "not_this_doctor",
            }.get(error.code, "unavailable")
            message = (
                error.public_message
                if state.language == "en"
                else spoken(state.language, localized)
            )
            return Direct(message, operation.action)
        operation.status = "completed"
        state.chosen_slot = None
        confirmation.reset()
        state.active_flow_state.transition(FlowStep.COMPLETED)
        if operation.action == "book_appointment":
            state.booked_this_call = [*state.booked_this_call, str(result.id)][-20:]
        # A time just booked is no longer on offer.
        booked_at = result.starts_at.isoformat()
        state.active_flow_state.offered_slots = [
            slot
            for slot in state.active_flow_state.offered_slots
            if not (
                str(slot.get("provider_id")) == str(result.provider_id)
                and _same_instant(slot.get("starts_at"), booked_at)
            )
        ]
        state.doctor_reminded = state.visit_type_asked = False
        state.listed_own_appointments = False
        state.visit_type = None
        state.doctor_from_turn = len(state.transcript_turns)
        if operation.action == "book_appointment" and state.still_to_book:
            # The next person in the group: the same doctor unless they say otherwise,
            # and their own kind of visit.
            following = state.still_to_book.pop(0)
            state.booking_for = None if themselves(following) else following
            state.asked_who_for = True
            state.doctor_settled = True
            state.chosen_doctor = str(result.provider_id)
        else:
            # Another booking on this call starts with the kind of visit and the doctor.
            state.doctor_settled = False
            state.booking_for = None
            state.asked_who_for = False
            state.chosen_doctor = None
            state.still_to_book = []
        ConversationStateManager.record_tool_call(state, operation.action)
        return Direct(message, operation.action)
