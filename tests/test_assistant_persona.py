"""The clinic's assistant: its name in the greeting and the prompt, how it speaks of
itself, and that it says it is an AI when the clinic asks it to."""

from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.prompts import system_prompt
from app.conversation.locales import LanguagePolicy
from app.conversation.manager import ConversationStateManager
from app.languages import CODES, as_speaker, pack
from app.settings.defaults import default_settings
from app.settings.schemas import ReceptionistSettings
from app.voice.opening import opening


def receptionist(**changes: Any) -> ReceptionistSettings:
    base = default_settings("Lotus Clinic").receptionist.model_dump()
    return ReceptionistSettings.model_validate({**base, **changes})


def hindi(**changes: Any) -> ReceptionistSettings:
    policy = LanguagePolicy(default_language="en", enabled_languages=["en", "hi", "gu"])
    return receptionist(languages=policy.model_dump(), **changes)


def test_the_clinic_greeting_says_the_name_where_it_asks() -> None:
    settings = receptionist(
        persona_name="Priya",
        greeting="Thanks for calling {clinic}, this is {assistant}. How can I help?",
    )
    assert (
        settings.greeting_in("en", "Lotus Clinic")
        == "Thanks for calling Lotus Clinic, this is Priya. How can I help?"
    )


def test_a_greeting_without_the_place_is_said_as_written() -> None:
    settings = receptionist(persona_name="Priya")
    assert settings.greeting_in("en", "Lotus Clinic") == (
        "Thanks for calling Lotus Clinic! How can I help you today?"
    )


def test_other_languages_get_the_product_greeting_with_the_name_in_their_script() -> None:
    settings = hindi(persona_name="Priya", persona_names={"hi": "प्रिया"})
    assert settings.greeting_in("hi", "Lotus Clinic") == (
        "नमस्ते, Lotus Clinic से मैं प्रिया बोल रही हूँ। बताइए, मैं आपकी क्या मदद कर सकती हूँ?"
    )
    # Gujarati has no name of its own: the main one.
    assert "Priya" in settings.greeting_in("gu", "Lotus Clinic")
    # Without a name, the plain greeting.
    assert "बोल रही" not in hindi().greeting_in("hi", "Lotus Clinic")


def test_a_male_assistant_speaks_as_a_man() -> None:
    settings = hindi(persona_name="Rahul", persona_gender="male", disclose_ai=True)
    greeting = settings.greeting_in("hi", "Lotus Clinic")
    assert "बोल रहा हूँ" in greeting and "कर सकता हूँ" in greeting
    assert "सकती" not in greeting and "रही" not in greeting
    assert settings.disclosure_in("hi") == "बता दूँ, मैं क्लिनिक का AI असिस्टेंट हूँ।"


@pytest.mark.parametrize(
    "changes",
    [
        {"greeting": "Hi, this is {assistant}. How can I help?"},
        {"greetings": {"hi": "नमस्ते, मैं {assistant} हूँ।"}},
        {"persona_names": {"hi": "प्रिया"}},
        {"persona_name": "Priya", "persona_names": {"hi": "प्रि{या}"}},
        {"persona_name": "Priya", "persona_names": {"xx": "Priya"}},
        {"persona_gender": "other"},
    ],
)
def test_settings_that_cannot_be_said_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        hindi(**changes)


def test_the_disclosure_is_said_only_when_the_clinic_asks() -> None:
    assert receptionist().disclosure_in("en") is None
    assert receptionist(disclose_ai=True).disclosure_in("en") == (
        "Just so you know, I'm the clinic's AI assistant."
    )


def test_new_clinics_in_europe_disclose_by_default() -> None:
    assert default_settings("Praxis", "Europe/Berlin").receptionist.disclose_ai
    assert not default_settings("Lotus", "Asia/Kolkata").receptionist.disclose_ai


def test_the_disclosure_comes_after_the_greeting_and_before_its_question() -> None:
    lines = opening(
        "Thanks for calling Lotus Clinic, this is Priya. How can I help?",
        hello=None,
        closed="We're closed right now.",
        disclosure="Just so you know, I'm the clinic's AI assistant.",
    )
    assert [line.text for line in lines] == [
        "Thanks for calling Lotus Clinic, this is Priya.",
        "Just so you know, I'm the clinic's AI assistant.",
        "We're closed right now.",
        "How can I help?",
    ]
    assert all(line.cache for line in lines)


def prompt_for(settings: ReceptionistSettings) -> str:
    configuration = default_settings("Lotus Clinic").model_copy(update={"receptionist": settings})
    session = MagicMock(configuration=configuration, channel="voice", contact=None)
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    return " ".join(system_prompt(session, state).split())


def test_the_prompt_knows_the_name_and_how_the_assistant_speaks() -> None:
    prompt = prompt_for(
        hindi(persona_name="Rahul", persona_names={"hi": "राहुल"}, persona_gender="male")
    )
    assert "Your name is Rahul, the AI assistant of Lotus Clinic." in prompt
    assert '{"hi": "राहुल"}' in prompt
    assert "You speak as a man" in prompt and "You speak as a woman" not in prompt
    assert "सकती" not in prompt.replace('सकती हूँ", "समझ गई', "")


def test_an_english_only_clinic_is_not_told_about_gendered_words() -> None:
    prompt = prompt_for(receptionist())
    assert "You speak as" not in prompt and "Your name is" not in prompt


@pytest.mark.parametrize("code", CODES)
def test_every_language_can_greet_by_name_and_disclose(code: str) -> None:
    words = pack(code)
    named = words.clinic_texts["greeting_named"]
    assert "{clinic}" in named and "{assistant}" in named
    assert words.messages["ai_disclosure"]
    lines = (
        named,
        words.messages["ai_disclosure"],
        *(line for said in words.comfort.values() for line in said),
    )
    for feminine in words.masculine:
        assert any(feminine in line for line in lines), feminine
    assert as_speaker(named, code, "female") == named
