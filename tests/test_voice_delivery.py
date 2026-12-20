import asyncio
from typing import Any
from uuid import uuid4

import pytest

from app.conversation.manager import ConversationStateManager
from app.voice.pipeline import Speech, VoicePipeline
from app.voice.stt.base import TranscriptionResult
from app.voice.stt.flux import FluxLiveStream
from app.voice.stt.live import DeepgramLiveStream
from app.voice.stt.sarvam import SarvamLiveStream
from tests.test_voice_latency import FakeSocket, started_pipeline, turn
from tests.voice_sim import Line, ScriptedSTT, TimedTTS


@pytest.mark.parametrize("vendor", ["flux", "nova", "sarvam"])
@pytest.mark.parametrize("words", ["Yes", "हाँ", "હા", "Sí", "Oui", "Ja", "Sim", "Haan ji"])
async def test_final_replay_is_distinct_from_repeating_a_word(vendor: str, words: str) -> None:
    def result(index: int) -> dict[str, Any]:
        if vendor == "flux":
            return turn("EndOfTurn", words, turn_index=index)
        if vendor == "sarvam":
            return {"event": "transcript.final", "text": words, "utterance_idx": index}
        return {
            "type": "Results",
            "is_final": True,
            "start": index,
            "speech_final": True,
            "channel": {"alternatives": [{"transcript": words, "confidence": 0.8}]},
        }

    socket = FakeSocket([result(i) for i in (1, 1, 0, 2)])
    stream = (
        FluxLiveStream(socket, 1)
        if vendor == "flux"
        else SarvamLiveStream(socket, 1)
        if vendor == "sarvam"
        else DeepgramLiveStream(socket, "en", 1)
    )
    try:
        async with asyncio.timeout(1):
            results = stream.results()
            assert (await anext(results)).text == words
            assert (await anext(results)).text == words
            assert socket.incoming.empty()
    finally:
        await stream.close()


async def test_deepgram_empty_endpoint_keeps_confidence_of_final_words() -> None:
    socket = FakeSocket(
        [
            {
                "type": "Results",
                "is_final": True,
                "channel": {"alternatives": [{"transcript": "hello", "confidence": 0.42}]},
            },
            {"type": "UtteranceEnd"},
        ]
    )
    stream = DeepgramLiveStream(socket, "en", 1)
    try:
        results = stream.results()
        assert not (await anext(results)).is_final
        final = await anext(results)
        assert final.is_final and final.confidence == 0.42
    finally:
        await stream.close()


async def test_missing_playback_mark_expires_without_claiming_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.voice.pipeline.MARK_GRACE_SECONDS", 0.01)
    line = Line()
    pipeline = await started_pipeline(line, TimedTTS(first_byte=0))
    line.pipeline = None
    speech = Speech.ready("Confirm Friday?", bytes([255]) * 160)
    try:
        assert await pipeline.play(speech)
        async with asyncio.timeout(1):
            await pipeline.wait_played()
        pipeline.acknowledge_playback(line.sent[-1][1]["mark"]["name"])
        assert not speech.played and not pipeline.audio_pending
    finally:
        await pipeline.close()


@pytest.mark.parametrize("decision", ["booking", "identity", "transfer", "ordinary"])
async def test_early_yes_cannot_answer_a_later_consent_prompt(decision: str) -> None:
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "1" * 32)
    line, stt = Line(), ScriptedSTT()
    asked: list[str] = []
    done = asyncio.Event()

    async def reply(result: TranscriptionResult) -> None:
        asked.append(result.text)
        if len(asked) > 1:
            done.set()
            return
        stt.stream.say("Yes.")
        await asyncio.sleep(0.03)
        state.last_agent_response = "Is that right?"
        if decision == "booking":
            state.confirmation_state.request("book", {}, "Is that right?")
        elif decision == "identity":
            state.identity_state.pending_name = "Sam"
        elif decision == "transfer":
            state.safety_state.transfer_offered = True
        if decision != "ordinary":
            done.set()

    pipeline = VoicePipeline(
        "MZ" + "1" * 32,
        stt,
        TimedTTS(first_byte=0),
        line.send,
        conversation_state=state,
        on_transcript=reply,
    )
    await pipeline.start()
    try:
        stt.stream.say("Tell me about tomorrow.")
        async with asyncio.timeout(1):
            await done.wait()
            await asyncio.sleep(0.03)
        assert asked == ["Tell me about tomorrow."] + (["Yes."] if decision == "ordinary" else [])
    finally:
        await pipeline.close()


async def test_yes_during_pending_readback_requests_clarification() -> None:
    from app.conversation.state import AppointmentOperation

    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "1" * 32)
    line, stt = Line(), ScriptedSTT()
    done = asyncio.Event()
    heard: list[str] = []

    async def reply(result: TranscriptionResult) -> None:
        heard.append(result.text)
        if len(heard) == 1:
            state.appointment_operation = AppointmentOperation(
                action="book_appointment", params={}, key=str(uuid4()), summary="Book?"
            )
            state.confirmation_state.request("book_appointment", {}, "Book?")
            stt.stream.say("Yes.")
            await asyncio.sleep(0.05)
            state.last_agent_response = "Book?"
        else:
            done.set()

    pipeline = VoicePipeline(
        "MZ" + "1" * 32,
        stt,
        TimedTTS(first_byte=0),
        line.send,
        conversation_state=state,
        on_transcript=reply,
    )
    await pipeline.start()
    try:
        stt.stream.say("Book for tomorrow")
        async with asyncio.timeout(2):
            await done.wait()
        assert heard == ["Book for tomorrow", "Yes."]
        assert state.reply_cut_off
    finally:
        await pipeline.close()
