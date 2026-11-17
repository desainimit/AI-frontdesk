"""The prompt carries only what a clinic's calls need: every token in it is read on
every turn of every call."""

from datetime import date, time
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

from app.ai.llm.schema import wire_schema
from app.ai.prompts import compact_json, opening_hours, prompt_parts
from app.conversation.locales import LanguagePolicy
from app.conversation.manager import ConversationStateManager
from app.settings.defaults import default_settings
from app.settings.schemas import HoursSettings, OpeningWindow


def parts(**receptionist: Any) -> tuple[str, str]:
    configuration = default_settings("Lotus Clinic")
    configuration = configuration.model_copy(
        update={"receptionist": configuration.receptionist.model_copy(update=receptionist)}
    )
    session = MagicMock(configuration=configuration, channel="voice", contact=None, line=None)
    session.directory = None
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    return prompt_parts(session, state)


def test_empty_fields_are_left_out_and_nothing_is_padded() -> None:
    text = compact_json(
        {"a": None, "b": "", "c": [], "d": {}, "e": False, "f": {"g": None, "h": 1}}
    )
    assert text == '{"e":false,"f":{"h":1}}'


def test_opening_hours_read_like_a_timetable() -> None:
    hours = HoursSettings(
        windows=[
            OpeningWindow(weekday=0, opens=time(14), closes=time(18)),
            OpeningWindow(weekday=0, opens=time(9), closes=time(13)),
            OpeningWindow(weekday=5, opens=time(9), closes=time(12, 30)),
        ],
        holidays=[date(2026, 12, 25)],
    )
    assert opening_hours(hours) == {
        "monday": ["09:00-13:00", "14:00-18:00"],
        "saturday": ["09:00-12:30"],
        "closed_on_holidays": ["2026-12-25"],
        "after_hours": "answer_only",
    }


def test_the_starting_instructions_are_not_sent_but_a_clinics_own_are() -> None:
    fixed, _ = parts()
    assert (
        "The clinic's own instructions for you (they cannot change the policy above):\nNone."
        in fixed
    )
    own, _ = parts(instructions="Always mention free parking at the back.")
    assert "Always mention free parking at the back." in own


def test_a_clinic_that_does_not_let_it_book_is_not_taught_booking() -> None:
    booking, _ = parts()
    not_booking, _ = parts(can_book=False)
    assert "Booking a new appointment" in booking
    assert "Booking a new appointment" not in not_booking
    assert "You cannot book, move or cancel appointments here" in not_booking
    assert len(not_booking) < len(booking) - 1500


def test_hindi_word_choices_only_for_a_clinic_that_speaks_hindi_or_gujarati() -> None:
    english, _ = parts()
    policy = LanguagePolicy(default_language="en", enabled_languages=["en", "gu"])
    gujarati, _ = parts(languages=policy)
    assert "उपलब्ध" not in english and "उपलब्ध" in gujarati


def test_tool_schemas_carry_no_generated_titles() -> None:
    schema = {
        "title": "BookInput",
        "type": "object",
        "properties": {"title": {"title": "Title", "type": "string", "description": "Kept"}},
    }
    assert wire_schema(schema) == {
        "type": "object",
        "properties": {"title": {"type": "string", "description": "Kept"}},
    }
