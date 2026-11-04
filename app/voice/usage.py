"""Count what a call uses of each paid service, so its cost can be shown.

Recognition is billed by the second of audio sent, voices by the character. Every real
provider is wrapped where it is built (app/voice/factory.py); the wrapper adds to the
meter of the call it runs in. Phrases played from the cache never reach a provider,
so they cost nothing and are not counted.
"""

import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import CallUsage
from app.calls.models import Call, PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.platform.prices import phone_lines, price, recognition_key, voice_key
from app.voice.stt.base import SpeechToTextProvider, STTStream, TranscriptionResult
from app.voice.tts.base import TextToSpeechProvider

logger = logging.getLogger(__name__)


class SpeechMeter:
    """Seconds heard and characters spoken on one call, by service and model."""

    def __init__(self) -> None:
        self.heard: defaultdict[str, float] = defaultdict(float)
        self.spoken: defaultdict[str, int] = defaultdict(int)


_current: ContextVar[SpeechMeter | None] = ContextVar("speech_meter", default=None)


def start_metering() -> SpeechMeter:
    """A new meter for the call this task (and the tasks it starts) runs."""
    meter = SpeechMeter()
    _current.set(meter)
    return meter


def _bytes_per_second(sample_rate: int, encoding: str) -> int:
    width = 1 if encoding in ("mulaw", "ulaw", "alaw") else 2
    return max(sample_rate, 1) * width


class _MeteredStream:
    def __init__(self, stream: STTStream, key: str, bytes_per_second: int) -> None:
        self._stream, self._key, self._rate = stream, key, bytes_per_second

    async def send_audio(self, audio: bytes) -> None:
        meter = _current.get()
        if meter is not None:
            meter.heard[self._key] += len(audio) / self._rate
        await self._stream.send_audio(audio)

    async def close(self) -> None:
        await self._stream.close()

    def results(self) -> AsyncIterator[TranscriptionResult]:
        return self._stream.results()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _Transparent:
    """Stands in for the provider it wraps: its class, attributes and settings."""

    _provider: Any

    def __init__(self, provider: Any, key: str) -> None:
        object.__setattr__(self, "_provider", provider)
        object.__setattr__(self, "_key", key)

    @property
    def __class__(self) -> type[Any]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return cast(type[Any], type(self._provider))

    def __setattr__(self, name: str, value: Any) -> None:
        # A replaced method or setting belongs to the provider, and reads back as set.
        setattr(self._provider, name, value)
        object.__setattr__(self, name, value)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)


class MeteredRecognition(_Transparent):
    _key: str

    @property
    def name(self) -> str:
        return self._provider.name

    async def create_stream(self, sample_rate: int = 8000, encoding: str = "linear16") -> STTStream:
        stream = await self._provider.create_stream(sample_rate, encoding)
        return _MeteredStream(stream, self._key, _bytes_per_second(sample_rate, encoding))

    async def transcribe(self, audio: bytes, sample_rate: int = 8000) -> TranscriptionResult:
        meter = _current.get()
        if meter is not None:
            meter.heard[self._key] += len(audio) / _bytes_per_second(sample_rate, "linear16")
        return await self._provider.transcribe(audio, sample_rate)

    async def health(self) -> bool:
        return await self._provider.health()


class MeteredVoice(_Transparent):
    _key: str

    @property
    def name(self) -> str:
        return self._provider.name

    def _count(self, text: str) -> None:
        meter = _current.get()
        if meter is not None:
            meter.spoken[self._key] += len(text)

    def synthesize(self, text: str, *args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
        self._count(text)
        return self._provider.synthesize(text, *args, **kwargs)

    async def health(self) -> bool:
        return await self._provider.health()

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._provider, name)
        if name != "synthesize_ulaw":
            return found

        # The direct path some providers have for phone audio is metered the same way.
        def synthesize_ulaw(text: str, *args: Any, **kwargs: Any) -> Any:
            self._count(text)
            return found(text, *args, **kwargs)

        return synthesize_ulaw


def metered_recognition[P: SpeechToTextProvider](
    provider: P, vendor: str, model: str = "", language: str = ""
) -> P:
    """The provider, counting what it hears. Its own methods stay reachable."""
    return cast(P, MeteredRecognition(provider, recognition_key(vendor, model, language)))


def metered_voice[V: TextToSpeechProvider](provider: V, vendor: str, model: str = "") -> V:
    """The provider, counting what it speaks. Its own methods stay reachable."""
    return cast(V, MeteredVoice(provider, voice_key(vendor, model)))


def usage_rows(
    tenant_id: UUID, call_id: UUID, meter: SpeechMeter, number: str | None, seconds: float
) -> list[CallUsage]:
    today = datetime.now(UTC).date()
    used = [("recognition", key, round(heard, 2)) for key, heard in meter.heard.items()]
    used += [("voice", key, float(count)) for key, count in meter.spoken.items()]
    if number is not None:
        used += [("phone", key, float(minutes)) for key, minutes in phone_lines(number, seconds)]
    rows: list[CallUsage] = []
    for kind, key, units in used:
        if units <= 0:
            continue
        priced = price(kind, key, units, today)
        rows.append(
            CallUsage(
                tenant_id=tenant_id,
                call_id=call_id,
                kind=kind,
                service=key,
                units=units,
                cost=None if priced is None else round(priced[0], 6),
                currency="USD" if priced is None else priced[1],
            )
        )
    return rows


async def record_call_usage(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    call_id: UUID,
    meter: SpeechMeter,
) -> None:
    """Best effort, after the call has been finished: a lost row never disturbs anyone.

    Phone minutes run from the start of the call to its end, on the clinic number dialled.
    """
    try:
        async with sessions.begin() as database:
            await set_tenant_scope(database, tenant_id)
            call = (
                await database.execute(
                    select(PhoneNumber.number, Call.started_at, Call.ended_at)
                    .join(PhoneNumber, PhoneNumber.id == Call.phone_number_id)
                    .where(Call.tenant_id == tenant_id, Call.id == call_id)
                )
            ).first()
            number, seconds = None, 0.0
            if call is not None and call.started_at is not None:
                number = call.number
                ended = call.ended_at or datetime.now(UTC)
                seconds = (ended - call.started_at).total_seconds()
            database.add_all(usage_rows(tenant_id, call_id, meter, number, seconds))
    except Exception:
        logger.warning("call_usage_not_recorded")
