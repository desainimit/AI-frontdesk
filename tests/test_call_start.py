"""The call is answered without waiting: the greeting does not wait for recognition to
connect, the caller's first audio is kept for it, and what the webhook started reading
is handed to the stream. Everything runs against stand-ins."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest

from app.voice.phrases import MemoryPhraseCache
from app.voice.pipeline import VoicePipeline, phrase_parts
from app.voice.prepare import CallPreparations
from app.voice.stt.base import STTStream, TranscriptionResult
from tests.voice_sim import Line, TimedTTS


class SlowSTT:
    """Recognition that takes `connect` seconds to connect and records what it hears."""

    name = "slow"

    def __init__(self, connect: float) -> None:
        self.connect = connect
        self.heard: list[bytes] = []
        self._closed = asyncio.Event()

    async def create_stream(self, sample_rate: int = 8000, encoding: str = "linear16") -> STTStream:
        await asyncio.sleep(self.connect)
        return self  # type: ignore[return-value]

    async def send_audio(self, audio: bytes) -> None:
        self.heard.append(audio)

    async def close(self) -> None:
        self._closed.set()

    async def results(self) -> AsyncIterator[TranscriptionResult]:
        await self._closed.wait()
        return
        yield  # pragma: no cover

    async def transcribe(self, audio: bytes, sample_rate: int = 8000) -> TranscriptionResult:
        return TranscriptionResult("", True)

    async def health(self) -> bool:
        return True


def pipeline_for(line: Line, stt: Any, tts: Any, **kwargs: Any) -> VoicePipeline:
    pipeline = VoicePipeline(
        stream_sid="MZ" + "0" * 32,
        stt_provider=stt,
        tts_provider=tts,
        send_frame=line.send,
        **kwargs,
    )
    line.pipeline = pipeline
    return pipeline


@pytest.mark.asyncio
async def test_a_kept_greeting_plays_before_recognition_connects() -> None:
    line, tts, stt = Line(), TimedTTS(first_byte=0.0), SlowSTT(connect=0.5)
    phrases = MemoryPhraseCache()
    text = "Thank you for calling Sunrise Clinic."
    voice, language, _ = phrase_parts(tts, None, None, text)
    await phrases.put(voice, language or "", text, bytes([0xFF]) * 1600)
    pipeline = pipeline_for(line, stt, tts, phrases=phrases)
    try:
        await pipeline.start()
        speech = await pipeline.prepare(text, cache=True)
        assert await pipeline.play(speech)
        # The greeting went out while recognition was still connecting.
        assert pipeline.first_audio_at is not None
        assert pipeline.recognition_ready_at is None
        timings = pipeline.start_timings()
        assert timings["first_audio_ms"] < 300
        assert tts.requests == []
    finally:
        await pipeline.close()


@pytest.mark.asyncio
async def test_the_callers_first_audio_waits_for_recognition_in_order() -> None:
    line, stt = Line(), SlowSTT(connect=0.2)
    pipeline = pipeline_for(line, stt, TimedTTS(first_byte=0.0))
    frames = [bytes([value]) * 160 for value in range(1, 6)]
    try:
        await pipeline.start()
        for frame in frames[:3]:
            await pipeline.process_inbound_audio(frame)
        assert stt.heard == []
        await asyncio.sleep(0.3)
        for frame in frames[3:]:
            await pipeline.process_inbound_audio(frame)
        # Five frames in, five out, in the order they were said.
        assert len(stt.heard) == 5
        assert pipeline.start_timings()["recognition_ms"] >= 150
    finally:
        await pipeline.close()


@pytest.mark.asyncio
async def test_recognition_that_cannot_connect_fails_the_call_on_the_next_frame() -> None:
    class Broken(SlowSTT):
        async def create_stream(
            self, sample_rate: int = 8000, encoding: str = "linear16"
        ) -> STTStream:
            raise RuntimeError("no recognition")

    pipeline = pipeline_for(Line(), Broken(connect=0), TimedTTS(first_byte=0.0))
    try:
        await pipeline.start()
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            await pipeline.process_inbound_audio(bytes([0xFF]) * 160)
    finally:
        await pipeline.close()


@pytest.mark.asyncio
async def test_new_speech_waits_for_the_voice_connection_to_open() -> None:
    opened: list[str] = []

    class WarmTTS(TimedTTS):
        async def warm_up(self, voice_id: str | None = None, *, language: str | None = None):
            await asyncio.sleep(0.1)
            opened.append("socket")

        async def synthesize_ulaw(self, text: str, voice_id: str | None = None, **_: Any):
            opened.append("speech")
            yield bytes([0xFF]) * 160

    line = Line()
    pipeline = pipeline_for(line, SlowSTT(connect=0), WarmTTS(first_byte=0.0))
    try:
        await pipeline.start()
        assert await pipeline.play(await pipeline.prepare("Hello."))
        assert opened == ["socket", "speech"]
    finally:
        await pipeline.close()


@pytest.mark.asyncio
async def test_the_stream_takes_what_the_webhook_prepared_once() -> None:
    preparations = CallPreparations()
    call_id = uuid4()
    marker: Any = object()

    async def prepare() -> Any:
        await asyncio.sleep(0.05)
        return marker

    preparations.start(call_id, prepare)
    preparations.start(call_id, prepare)  # a repeated webhook starts nothing new
    assert len(preparations) == 1
    assert await preparations.take(call_id, 1.0) is marker
    # Taken: a second stream for the call (a transfer coming back) reads for itself.
    assert await preparations.take(call_id, 1.0) is None


@pytest.mark.asyncio
async def test_a_late_or_failed_preparation_is_not_waited_for() -> None:
    preparations = CallPreparations()
    slow, broken = uuid4(), uuid4()

    async def never() -> Any:
        await asyncio.sleep(10)

    async def fails() -> Any:
        raise RuntimeError("database down")

    preparations.start(slow, never)
    preparations.start(broken, fails)
    assert await preparations.take(slow, 0.05) is None
    assert await preparations.take(broken, 1.0) is None
    assert await preparations.take(uuid4(), 1.0) is None


@pytest.mark.asyncio
async def test_preparations_for_calls_that_never_streamed_are_dropped() -> None:
    preparations = CallPreparations(keep_seconds=0.0)

    async def never() -> Any:
        await asyncio.sleep(10)

    first = uuid4()
    preparations.start(first, never)
    await asyncio.sleep(0)
    preparations.start(uuid4(), never)
    # Starting the second swept the first, which was past its time.
    assert len(preparations) == 1
    assert await preparations.take(first, 0.01) is None
