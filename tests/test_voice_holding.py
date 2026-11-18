"""A long lookup is never dead air, however late in the call, and words said while a reply
is being worked out are answered together (17 Nov: seven silent seconds four minutes in)."""

from itertools import pairwise
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.ai.engine import Done, Say, Working
from app.languages import pack
from app.voice.pipeline import VoicePipeline
from app.voice.stt.base import TranscriptionResult
from tests.test_voice_latency import ScriptedEngine, SilentSTT, receptionist_for, started_pipeline
from tests.voice_sim import Line, TimedTTS

HOLDING = set(pack("en").holding)
FILLERS = set(pack("en").fillers)


@pytest.fixture(autouse=True)
def quick_timers(monkeypatch: Any) -> None:
    monkeypatch.setattr("app.voice.receptionist.record_turn", AsyncMock())
    monkeypatch.setattr("app.voice.receptionist.FILLER_AFTER_SECONDS", 0.1)
    monkeypatch.setattr("app.voice.receptionist.HOLD_AFTER_SECONDS", 0.15)


async def reply_with(receptionist: Any, script: list[tuple[float, Any]], words: str) -> None:
    receptionist.engine = ScriptedEngine(script)
    await receptionist.reply(TranscriptionResult(words, True))


@pytest.mark.asyncio
async def test_a_long_lookup_gets_a_few_short_holding_lines_then_the_answer() -> None:
    line, tts = Line(), TimedTTS(first_byte=0.0)
    receptionist = receptionist_for(ScriptedEngine([]))
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    try:
        await reply_with(
            receptionist,
            [
                (0.0, Working("list_my_appointments", {})),
                (1.2, Say("Saturday at nine is free.")),
                (0.0, Done("answered", "Saturday at nine is free.")),
            ],
            "Move it to Saturday",
        )
    finally:
        await pipeline.close()
    held = [text for text in tts.requests if text in HOLDING]
    assert 1 <= len(held) <= 3
    assert all(first != second for first, second in pairwise(held))
    assert tts.requests[-1] == "Saturday at nine is free."
    # Holding lines are not part of what is remembered as the reply.
    assert receptionist.state.transcript_turns[-1].text == "Saturday at nine is free."


@pytest.mark.asyncio
async def test_a_quick_answer_needs_no_holding_line() -> None:
    line, tts = Line(), TimedTTS(first_byte=0.0)
    receptionist = receptionist_for(ScriptedEngine([]))
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    try:
        await reply_with(
            receptionist,
            [(0.02, Say("We open at nine.")), (0.0, Done("answered", "We open at nine."))],
            "When do you open?",
        )
    finally:
        await pipeline.close()
    assert not any(text in HOLDING | FILLERS for text in tts.requests)


@pytest.mark.asyncio
async def test_waiting_lines_come_round_again_on_a_long_call_but_never_twice_running() -> None:
    line, tts = Line(), TimedTTS(first_byte=0.0)
    receptionist = receptionist_for(ScriptedEngine([]))
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    try:
        # More slow replies than there are filler lines.
        for number in range(len(FILLERS) + 3):
            await reply_with(
                receptionist,
                [(0.2, Say(f"Answer {number}.")), (0.0, Done("answered", f"Answer {number}."))],
                f"Question {number}",
            )
    finally:
        await pipeline.close()
    waiting = [text for text in tts.requests if text in FILLERS | HOLDING]
    # Every slow reply got something said while it was worked out.
    assert len([text for text in waiting if text in FILLERS]) == len(FILLERS) + 3
    assert all(first != second for first, second in pairwise(waiting))


def test_words_that_queued_up_are_answered_together_as_the_newest_request() -> None:
    pipeline = VoicePipeline(
        stream_sid="MZ" + "0" * 32,
        stt_provider=SilentSTT(),
        tts_provider=TimedTTS(first_byte=0.0),
        send_frame=AsyncMock(),
    )
    pipeline._turns.put_nowait(TranscriptionResult("3:30.", True, confidence=0.7))  # pyright: ignore[reportPrivateUsage]
    first = TranscriptionResult("No, I want to reschedule it to Friday.", True, confidence=0.9)
    merged, count = pipeline._newest(first)  # pyright: ignore[reportPrivateUsage]
    assert merged.text == "No, I want to reschedule it to Friday. 3:30."
    assert count == 1 and merged.confidence == 0.7
    assert pipeline._turns.empty()  # pyright: ignore[reportPrivateUsage]


def test_every_language_has_holding_lines() -> None:
    from app.languages import CODES

    for code in CODES:
        assert len(pack(code).holding) >= 3, code
