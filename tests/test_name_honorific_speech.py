"""A name and its "ji" are said together: in one script, so the voice does not change
language (and pause) between "Nimit" and "जी" (18 Nov)."""

import pytest

from app.ai.speech_text import one_script_honorifics, speakable
from app.ai.wording import spoken


@pytest.mark.parametrize(
    ("written", "said"),
    [
        ("नमस्ते Nimit जी!", "नमस्ते Nimit ji!"),
        ("Nimitજી, કેમ છો?", "Nimit ji, કેમ છો?"),
        ("Nimit ભાઈ", "Nimit bhai"),
        ("निमित ji, आपकी अपॉइंटमेंट", "निमित जी, आपकी अपॉइंटमेंट"),
        ("પૂજા ben", "પૂજા બેન"),
        ("Rao साहब", "Rao sahab"),
    ],
)
def test_the_honorific_is_said_in_the_names_script(written: str, said: str) -> None:
    assert one_script_honorifics(written) == said


@pytest.mark.parametrize(
    "text",
    [
        "निमित जी, आपकी अपॉइंटमेंट बुक हो गई है।",
        "Thank you, Nimit ji.",
        "નિમિતભાઈ, કેમ છો?",
        "નિમિત જી",
        "Hi Ben! Benji is here.",
        "Okay, so that's Doctor Rao tomorrow at ten.",
    ],
)
def test_one_script_is_left_as_written(text: str) -> None:
    assert one_script_honorifics(text) == text


@pytest.mark.parametrize("language", ["hi", "hi-Latn", "gu"])
@pytest.mark.parametrize("name", ["Nimit", "निमित", "નિમિત"])
def test_greeting_and_goodbye_never_mix_scripts_in_the_name(language: str, name: str) -> None:
    for key in ("hello_name", "farewell_name"):
        line = speakable(spoken(language, key, name=name, clinic="Sunrise"), language)
        start = line.index(name)
        title = line[start + len(name) :].lstrip()[:4]
        if name == "Nimit":
            assert title.startswith("ji"), line
        else:
            assert title[:1] not in "jJ", line


@pytest.mark.parametrize("language", ["en", "de", "es", "fr", "pt"])
def test_other_languages_say_the_name_alone(language: str) -> None:
    line = speakable(spoken(language, "hello_name", name="Nimit"), language)
    assert "Nimit" in line and "ji" not in line
