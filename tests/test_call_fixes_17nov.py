"""What went wrong on the 17 Nov evening call: a yes with "Ma'am" never booked, the same
question came back four times, and the receptionist then said it was booked."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.ai.engine import NOT_BOOKED
from app.ai.llm.base import UserTurn
from app.ai.tools.appointments import AppointmentFlow
from app.ai.wording import spoken
from app.conversation.confirmation import confirmation_answer, leans_yes, only_a_no
from app.conversation.manager import ConversationStateManager
from app.conversation.promises import claims_a_booking
from app.conversation.state import AppointmentOperation
from tests.test_voice_transfer import call, clinic, turn, voice_engine


@pytest.mark.parametrize(
    "words",
    ["हाँ Ma'am, done कर दीजिए।", "हाँ Ma'am.", "Yes Ma'am.", "Yes madam", "હા બેન", "हाँ जी Sir."],
)
def test_a_yes_said_to_madam_or_sir_is_a_yes(words: str) -> None:
    assert confirmation_answer(words) is True


@pytest.mark.parametrize("words", ["No madam", "नहीं Ma'am मुझे 5 बजे ही चाहिए।"])
def test_a_no_said_to_madam_is_still_a_no(words: str) -> None:
    assert confirmation_answer(words) is False


def test_a_plain_no_to_madam_is_only_a_no() -> None:
    assert only_a_no("No madam")


def test_an_unclear_yes_leans_yes_but_another_time_does_not() -> None:
    assert leans_yes("Yes Ma'am कितनी बार बोलूँ मैं?")
    assert not leans_yes("हाँ लेकिन 5 बजे")
    assert not leans_yes("मुझे सोचना पड़ेगा")


@pytest.mark.parametrize(
    "text",
    [
        "कल शाम पाँच बजे का appointment Dr. Dhruvil के साथ बुक कर दिया है।",
        "माफ़ कीजिए, आपको तकलीफ़ हुई। मैं अभी बुक कर देती हूँ।",
        "Your appointment is booked.",
        "Done, I've booked it for you.",
        "તમારી appointment બુક થઈ ગઈ છે.",
    ],
)
def test_saying_it_is_booked_is_noticed(text: str) -> None:
    assert claims_a_booking(text)


@pytest.mark.parametrize(
    "text",
    [
        "कल शाम साढ़े पाँच बजे का time खाली है। कौन सा ठीक रहेगा?",
        "Shall I book it for you?",
        "Doctor Rao has Tuesday at ten.",
    ],
)
def test_offering_or_asking_is_not_a_booking_claim(text: str) -> None:
    assert not claims_a_booking(text)


OFFERED = [{"when": "कल शाम साढ़े पाँच बजे", "starts_at": "2030-01-01T12:00:00Z"}]


async def test_saying_it_is_booked_when_nothing_is_makes_the_model_book_or_correct() -> None:
    built = voice_engine("कल शाम पाँच बजे का appointment बुक कर दिया है।", "जी।")
    session, state = call(clinic())
    state.language_state.primary_language = "hi"
    state.active_flow_state.offered_slots = OFFERED
    await turn(built, session, state, "Yes Ma'am")
    asked = built.model.requests[1].turns[-1]  # type: ignore[attr-defined]
    assert asked == UserTurn(NOT_BOOKED)


async def test_an_appointment_they_already_have_may_be_spoken_of() -> None:
    built = voice_engine("Yes, you're booked for Tuesday at ten.")
    session, state = call(clinic())
    state.active_flow_state.offered_slots = OFFERED
    state.listed_own_appointments = True
    await turn(built, session, state, "Is my appointment booked?")
    assert len(built.model.requests) == 1  # type: ignore[attr-defined]


def waiting_for_yes() -> tuple[Any, Any]:
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA1")
    state.language_state.primary_language = "hi"
    params: dict[str, Any] = {"provider_id": str(uuid4()), "starts_at": "2030-01-01T12:00:00Z"}
    state.appointment_operation = AppointmentOperation(
        action="book_appointment", params=params, key=str(uuid4()), summary="बुक कर दूँ?"
    )
    state.confirmation_state.request("book_appointment", params, "बुक कर दूँ?", 120)
    assert state.confirmation_state.expires_at is not None
    assert state.confirmation_state.expires_at > datetime.now(UTC) + timedelta(seconds=60)
    session = MagicMock(provider_call_id=None, allowed_tools={"book_appointment"})
    return session, state


async def test_an_unclear_yes_is_asked_once_more_plainly_and_the_offer_kept() -> None:
    session, state = waiting_for_yes()
    flow = AppointmentFlow.__new__(AppointmentFlow)
    unclear = "Yes Ma'am कितनी बार बोलूँ मैं?"
    asked = await flow.before_turn(session, state, unclear, None)
    assert asked is not None and asked.response == spoken("hi", "confirm_unclear")
    assert state.appointment_operation is not None
    # Asked once only: still unclear, it goes to the model as before.
    assert await flow.before_turn(session, state, unclear, None) is None
    assert state.appointment_operation is None
