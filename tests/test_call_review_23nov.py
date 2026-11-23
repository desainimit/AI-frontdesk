"""Call a95949e0 (23 Nov, Hindi): booking for the caller's mother. Each failure on that
call, as a test: a relation saved as a name, a name that could not be changed after
booking, a move to the same time refused as taken, a visit request asked about chest
pain, an asked time not said to be taken, and "Hi Nimit" said twice. No database,
model or provider is used."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.ai.engine import without_greeting
from app.ai.session import Session
from app.ai.tools.appointments import (
    AppointmentFlow,
    AvailabilityInput,
    asked_time_taken,
    times_offer,
)
from app.ai.wording import spoken
from app.conversation.for_whom import for_someone_else, only_a_relation
from app.conversation.manager import ConversationStateManager
from app.conversation.state import ConversationState, IdentifierType, VerificationStatus
from app.safety.classifier import SafetySignal
from app.safety.engine import SafetyEngine
from app.settings.defaults import default_settings

SEVEN_PM = datetime(2026, 11, 23, 13, 30, tzinfo=UTC)


def call_session() -> Session:
    settings = default_settings("Sunrise Clinic")
    return Session(
        uuid4(),
        uuid4(),
        "voice",
        uuid4(),
        settings,
        settings.receptionist.allowed_tools,
        provider_call_id="CA" + "0" * 32,
        contact="+919800000000",
    )


def known_caller(session: Session, language: str = "hi") -> ConversationState:
    state = ConversationStateManager.create_initial_state(
        session.conversation_id, session.tenant_id, "CA" + "0" * 32
    )
    state.language_state.establish(language, 0.9)
    identity = state.identity_state
    identity.patient_id = uuid4()
    identity.status = VerificationStatus.VERIFIED
    identity.identifier_type = IdentifierType.PHONE
    identity.verified_at = datetime.now(UTC)
    return state


# --- 1. "माता जी" is who she is, not her name


def test_relations_are_never_names_and_names_stay_names() -> None:
    for relation in ("माता जी", "मेरे माता जी", "mummy", "मम्मी", "mothers", "મમ્મી", "maa"):
        assert only_a_relation(relation, "hi"), relation
    for name in ("नयना बेन", "Nayna ben", "Sita Desai", "રીના બેન"):
        assert not only_a_relation(name, "hi"), name
    assert for_someone_else("मुझे मेरे माता जी को 1 बार दिखाना है।", "hi")
    assert for_someone_else("अह mothers को दिखाने के लिए लाना है।", "hi")


# --- 2. The name put on the appointment just booked


def flow(rename: str = "renamed") -> AppointmentFlow:
    built = AppointmentFlow.__new__(AppointmentFlow)
    row = MagicMock(status="booked", patient_id=uuid4(), provider_id=uuid4())
    row.starts_at = datetime.now(UTC) + timedelta(hours=5)
    built.appointments = MagicMock(get=AsyncMock(return_value=row))
    built.identity = MagicMock(rename=AsyncMock(return_value=rename))
    built._provider = AsyncMock(return_value=("Dr. Asha", "Asia/Kolkata"))  # type: ignore[method-assign]
    return built


@pytest.mark.asyncio
async def test_a_name_given_after_booking_goes_on_that_appointment() -> None:
    session = call_session()
    state = known_caller(session)
    state.booked_this_call = [str(uuid4())]
    built = flow()
    payload = MagicMock(model_dump=lambda: {"new_name": "नयना बेन"})
    result = cast(Any, await built.rename(session, state, payload))
    assert result.status == "name_changed" and "नयना बेन" in result.say
    cast(Any, built.identity).rename.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_relation_or_no_appointment_is_asked_about_not_saved() -> None:
    session = call_session()
    state = known_caller(session)
    relation = MagicMock(model_dump=lambda: {"new_name": "माता जी"})
    assert cast(Any, await flow().rename(session, state, relation)).status == "name_needed"
    named = MagicMock(model_dump=lambda: {"new_name": "Nayna ben"})
    # Not one booked on this call: an older appointment, so who they are comes first.
    assert cast(Any, await flow().rename(session, state, named)).status == "confirm_identity"
    state.identity_state.identifier_type = IdentifierType.CONFIRMED
    assert cast(Any, await flow().rename(session, state, named)).status == "appointment_needed"


@pytest.mark.asyncio
async def test_an_established_own_record_goes_to_the_team() -> None:
    session = call_session()
    state = known_caller(session, "en")
    state.booked_this_call = [str(uuid4())]
    payload = MagicMock(model_dump=lambda: {"new_name": "Nimit Desai"})
    result = cast(Any, await flow("for_the_team").rename(session, state, payload))
    assert result.status == "passed_to_team"
    assert result.say == spoken("en", "name_for_team")


# --- 4. "Bring my mother in" is not a possible emergency


class Reading:
    def __init__(self, kind: str, confidence: float) -> None:
        self.signal = SafetySignal(kind=kind, confidence=confidence, reason_code="unclear")  # type: ignore[arg-type]

    async def classify(self, *_: Any) -> SafetySignal:
        return self.signal


@pytest.mark.asyncio
async def test_a_visit_request_is_not_asked_about_symptoms() -> None:
    session = call_session()
    for kind in ("uncertain", "urgent"):
        state = known_caller(session)
        engine = SafetyEngine(cast(Any, Reading(kind, 0.8)), ask_first=True)
        assert await engine.evaluate(state, "नहीं मुझे मेरे माता जी को 1 बार दिखाना है।") is None
    # A weak "uncertain" with nothing said about health is not asked about either.
    state = known_caller(session, "en")
    engine = SafetyEngine(cast(Any, Reading("uncertain", 0.7)), ask_first=True)
    assert await engine.evaluate(state, "Can I come tomorrow evening?") is None
    # Real symptoms still are.
    state = known_caller(session, "en")
    engine = SafetyEngine(cast(Any, Reading("none", 0.9)), ask_first=True)
    assert await engine.evaluate(state, "I have chest pain right now") is not None


# --- 6. The asked time, when it is taken, is said first


def test_an_asked_time_that_is_taken_is_said_before_the_offer() -> None:
    session = call_session()
    command = AvailabilityInput(
        starts_at=SEVEN_PM - timedelta(hours=3), ends_at=SEVEN_PM, around=SEVEN_PM
    )
    taken = asked_time_taken(
        session, command, (SEVEN_PM - timedelta(hours=1)).isoformat(), "Asia/Kolkata", "hi"
    )
    assert taken
    offer = times_offer(session, "hi", "Dr. Asha", ["a", "b"], taken)
    assert offer.startswith(spoken("hi", "asked_not_free", time=taken))
    # The asked time itself is free: nothing to say about it.
    assert not asked_time_taken(session, command, SEVEN_PM.isoformat(), "Asia/Kolkata", "hi")


# --- "Hi Nimit" once


def test_a_second_hello_is_dropped_and_its_question_kept() -> None:
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    state.last_agent_response = "Thank you for calling Sunrise Clinic. How may I help you today?"
    assert without_greeting(state, [], "Hi Nimit, how can I help?") == "How can I help?"
    assert without_greeting(state, [], "नमस्ते निमित जी, बताइए क्या मदद करूँ?") == "बताइए क्या मदद करूँ?"
    assert without_greeting(state, [], "Hi Nimit!") == ""
    assert without_greeting(state, [], "Dr. Asha is free at five.") == "Dr. Asha is free at five."
    assert (
        without_greeting(state, ["Sure."], "Hi Nimit, how can I help?")
        == "Hi Nimit, how can I help?"
    )


# --- 3. "Keep 5:30, only change the name" is not a move into its own slot


@pytest.mark.asyncio
async def test_moving_an_appointment_to_its_own_time_moves_nothing() -> None:
    session = call_session()
    state = known_caller(session)
    state.identity_state.identifier_type = IdentifierType.CONFIRMED
    built = flow()
    row = await cast(Any, built.appointments).get()
    row.version = 1
    built.availability = MagicMock(slots=AsyncMock(return_value=[]))
    moved = {"appointment_id": uuid4(), "starts_at": row.starts_at}

    def dump(**_: object) -> dict[str, Any]:
        return dict(moved)

    payload = MagicMock(model_dump=dump)
    result = cast(Any, await built.propose(session, state, "reschedule_appointment", payload))
    assert result.status == "already_at_that_time"
    cast(Any, built.availability).slots.assert_not_awaited()
