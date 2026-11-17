"""From the 17 Nov test call: the call ends itself after the goodbye, "anything else?" is
heard however the model words it, a doctor who shares the assistant's name is told apart,
and the prompt's own lists are not looked up again."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from app.ai.engine import Say
from app.ai.prompts import identity, namesakes, prompt_parts
from app.ai.tools.registry import listed_in_prompt
from app.conversation.backchannel import wants_to_end
from app.conversation.manager import ConversationStateManager
from app.settings.defaults import default_settings
from app.voice.stt.base import TranscriptionResult
from tests.test_voice_latency import ScriptedEngine, receptionist_for, started_pipeline
from tests.voice_sim import Line, TimedTTS


async def test_a_goodbye_to_a_caller_who_was_closing_hangs_up_once_heard(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr("app.voice.receptionist.record_turn", AsyncMock())
    hung_up = AsyncMock()
    monkeypatch.setattr("app.voice.receptionist.hang_up", hung_up)
    line, tts = Line(), TimedTTS(first_byte=0.0)
    # The model says goodbye but does not ask to end the call, as on 17 Nov.
    receptionist = receptionist_for(ScriptedEngine([(0.0, Say("Okay, take care."))]))
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    try:
        await receptionist.reply(TranscriptionResult("okay thanks", True))
    finally:
        await pipeline.close()
    assert receptionist.state.said_farewell and hung_up.await_count == 1


async def test_a_goodbye_the_caller_did_not_start_waits_for_them(monkeypatch: Any) -> None:
    monkeypatch.setattr("app.voice.receptionist.record_turn", AsyncMock())
    hung_up = AsyncMock()
    monkeypatch.setattr("app.voice.receptionist.hang_up", hung_up)
    line, tts = Line(), TimedTTS(first_byte=0.0)
    receptionist = receptionist_for(ScriptedEngine([(0.0, Say("Alright, take care."))]))
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    try:
        await receptionist.reply(TranscriptionResult("I will think about the time", True))
    finally:
        await pipeline.close()
    # Silence or their own bye ends it (test_indian_calls); not straight away.
    assert receptionist.state.said_farewell and not hung_up.await_count


def test_anything_else_is_heard_however_it_is_worded() -> None:
    gujarati = "બરાબર, બીજી કોઈ મદદ જોઈતી હોય તો જણાવશો."
    assert wants_to_end("Thank you.", gujarati) and wants_to_end("Okay.", gujarati)
    assert wants_to_end("नहीं, धन्यवाद", "और कोई मदद चाहिए तो बताइए।")
    assert wants_to_end("nahi, thank you", "Aur kuch madad chahiye?")
    assert wants_to_end("no thanks", "Is there something else I can do?")


def test_a_doctor_with_the_assistants_name_is_told_apart() -> None:
    assert namesakes("Asha", ["Dr. Dhruvil", "Dr. Asha"]) == ["Dr. Asha"]
    assert namesakes("Priya", ["Dr. Asha"]) == []
    receptionist = default_settings("Lotus").receptionist.model_copy(
        update={"persona_name": "Asha"}
    )
    told = identity(receptionist, "Lotus", ["Dr. Asha"])
    assert "Dr. Asha shares your name" in told and "they mean Dr. Asha, never you" in told
    assert "shares your name" not in identity(receptionist, "Lotus", ["Dr. Rao"])


def test_the_namesake_reaches_the_prompt_from_the_call_directory() -> None:
    configuration = default_settings("Lotus")
    configuration = configuration.model_copy(
        update={
            "receptionist": configuration.receptionist.model_copy(update={"persona_name": "Asha"})
        }
    )
    directory = {"doctors": [{"id": str(uuid4()), "name": "Dr. Asha", "specialty": ""}]}
    session = MagicMock(
        configuration=configuration, channel="voice", contact=None, line=None, directory=directory
    )
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    fixed, _ = prompt_parts(session, state)
    assert "Dr. Asha shares your name" in fixed
    assert "never offer it again" in fixed


def test_what_the_prompt_lists_is_not_looked_up() -> None:
    whole: dict[str, Any] = {"doctors": [{}], "services": [{}]}
    assert listed_in_prompt(whole) == {"list_providers", "list_services"}
    # Which doctor works where is still a lookup.
    assert listed_in_prompt({**whole, "locations": ["North", "South"]}) == {"list_services"}
    assert listed_in_prompt({"doctors": [{}] * 40, "services": []}) == frozenset()
    assert listed_in_prompt(None) == frozenset()
