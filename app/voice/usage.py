"""Count what a call uses of each paid service, so its cost can be shown.

Recognition is billed by the second of audio sent, voices by the character. Every real
provider is wrapped where it is built (app/voice/factory.py); the wrapper adds to the
meter of the call it runs in. Phrases played from the cache never reach a provider,
so they cost nothing and are not counted.

Each use says whose account paid: the clinic's own connection or the platform's. A
clinic's own use is kept and priced like any other, so its bill is known too; the
screens show it apart from what the platform pays. The phone line is priced from the
list until Twilio's own price for the call is read (app/platform/reconcile.py).
"""

import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import CallUsage
from app.calls.models import Call, PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.platform.prices import (
    line_key,
    price,
    recognition_key,
    started_minutes,
    text_cost,
    text_key,
    voice_key,
)
from app.voice.stt.base import SpeechToTextProvider, STTStream, TranscriptionResult
from app.voice.tts.base import TextToSpeechProvider

logger = logging.getLogger(__name__)


PaidBy = Literal["platform", "clinic"]
# Twilio's price for a finished call is ready a minute or two after it ends.
FIRST_CHECK_AFTER = timedelta(minutes=2)


class SpeechMeter:
    """Seconds heard, characters spoken and tokens searched on one call, by service and
    model, and whose account each service is on."""

    def __init__(self) -> None:
        self.heard: defaultdict[str, float] = defaultdict(float)
        self.spoken: defaultdict[str, int] = defaultdict(int)
        # Document search: tokens by price key, and the keys whose tokens are estimated.
        self.searched: defaultdict[str, float] = defaultdict(float)
        self.searched_estimated: set[str] = set()
        self.recognition_paid_by: PaidBy = "platform"
        self.voice_paid_by: PaidBy = "platform"
        self.search_paid_by: PaidBy = "platform"
        # The audio stream runs from here; Twilio bills it by each started minute.
        self.started = monotonic()

    def stream_seconds(self) -> float:
        return monotonic() - self.started


_current: ContextVar[SpeechMeter | None] = ContextVar("speech_meter", default=None)


def current_meter() -> SpeechMeter | None:
    """The meter of the call this code runs in, if any."""
    return _current.get()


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
        await self._stream.send_audio(audio)
        meter = _current.get()
        if meter is not None:
            meter.heard[self._key] += len(audio) / self._rate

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


@dataclass(frozen=True)
class PhoneUse:
    """The phone side of one stream of a call."""

    number: str
    call_sid: str
    # The call so far, from its start; a stream after a transfer adds to it.
    seconds: float
    stream_sid: str | None
    stream_seconds: float
    paid_by: PaidBy
    provider: str = "twilio"


def usage_row(
    tenant_id: UUID,
    call_id: UUID | None,
    kind: str,
    key: str,
    units: float,
    *,
    paid_by: str,
    source: str = "measured",
    ref: str | None = None,
    check_after: datetime | None = None,
    priced: tuple[float, str] | None = None,
    on: datetime | None = None,
) -> CallUsage:
    """One use at that day's list price (or `priced`), in the provider's currency."""
    day = (on or datetime.now(UTC)).date()
    found = priced if priced is not None else price(kind, key, units, day)
    return CallUsage(
        tenant_id=tenant_id,
        call_id=call_id,
        kind=kind,
        service=key,
        units=units,
        cost=None if found is None else round(found[0], 10),
        currency="USD" if found is None else found[1],
        paid_by=paid_by,
        source=source,
        ref=ref,
        check_after=check_after,
        checks=0,
    )


def usage_rows(
    tenant_id: UUID, call_id: UUID, meter: SpeechMeter, phone: PhoneUse | None
) -> list[CallUsage]:
    rows = [
        usage_row(
            tenant_id,
            call_id,
            "recognition",
            key,
            round(heard, 2),
            paid_by=meter.recognition_paid_by,
        )
        for key, heard in meter.heard.items()
        if round(heard, 2) > 0
    ]
    rows += [
        usage_row(tenant_id, call_id, "voice", key, float(count), paid_by=meter.voice_paid_by)
        for key, count in meter.spoken.items()
        if count > 0
    ]
    rows += [
        usage_row(
            tenant_id,
            call_id,
            "embeddings",
            key,
            round(tokens, 2),
            paid_by=meter.search_paid_by,
            source="estimate" if key in meter.searched_estimated else "measured",
        )
        for key, tokens in meter.searched.items()
        if round(tokens, 2) > 0
    ]
    if phone is not None:
        line = started_minutes(phone.seconds)
        if line > 0:
            rows.append(
                usage_row(
                    tenant_id,
                    call_id,
                    "phone",
                    line_key(phone.number) if phone.provider == "twilio" else "telnyx:line",
                    float(line),
                    paid_by=phone.paid_by,
                    source="estimate",
                    ref=phone.call_sid,
                    check_after=datetime.now(UTC) + FIRST_CHECK_AFTER,
                )
            )
        stream = started_minutes(phone.stream_seconds)
        if stream > 0:
            rows.append(
                usage_row(
                    tenant_id,
                    call_id,
                    "phone",
                    f"{phone.provider}:stream",
                    float(stream),
                    paid_by=phone.paid_by,
                    ref=phone.stream_sid,
                )
            )
    return rows


async def save_usage(database: AsyncSession, rows: Sequence[CallUsage]) -> None:
    """Add the rows. A provider record already kept (the same call leg, stream or text)
    is not added twice: its estimate grows to the larger count, so a call that came back
    from a transfer is not counted twice, and a provider's own figure is never replaced."""
    for row in rows:
        values = {
            column.key: getattr(row, column.key)
            for column in CallUsage.__table__.columns
            if getattr(row, column.key, None) is not None
        }
        statement = insert(CallUsage).values(**values)
        if row.ref is None:
            await database.execute(statement)
            continue
        excluded = statement.excluded
        await database.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "kind", "ref"],
                index_where=text("ref IS NOT NULL"),
                set_={
                    "units": excluded.units,
                    "cost": excluded.cost,
                    **(
                        {
                            "currency": excluded.currency,
                            "source": excluded.source,
                            "check_after": None,
                        }
                        if row.source == "provider"
                        else {}
                    ),
                },
                where=(CallUsage.source == "estimate")
                & ((CallUsage.units < excluded.units) | (excluded.source == "provider")),
            )
        )


async def record_call_usage(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    call_id: UUID,
    meter: SpeechMeter,
    *,
    stream_sid: str | None = None,
    phone_paid_by: PaidBy = "platform",
) -> None:
    """Best effort, after the call has been finished: a lost row never disturbs anyone.

    The line is estimated from the start of the call to its end, on the clinic number
    dialled, and the stream from its own start. Twilio's figures replace the line's.
    """
    try:
        async with sessions.begin() as database:
            await set_tenant_scope(database, tenant_id)
            call = (
                await database.execute(
                    select(
                        PhoneNumber.number,
                        Call.started_at,
                        Call.ended_at,
                        Call.provider_call_id,
                        Call.telephony_provider,
                    )
                    .join(PhoneNumber, PhoneNumber.id == Call.phone_number_id)
                    .where(Call.tenant_id == tenant_id, Call.id == call_id)
                )
            ).first()
            phone = None
            if call is not None and call.started_at is not None:
                ended = call.ended_at or datetime.now(UTC)
                phone = PhoneUse(
                    call.number,
                    call.provider_call_id,
                    (ended - call.started_at).total_seconds(),
                    stream_sid,
                    meter.stream_seconds(),
                    phone_paid_by,
                    call.telephony_provider,
                )
            await save_usage(database, usage_rows(tenant_id, call_id, meter, phone))
    except Exception:
        logger.warning("call_usage_not_recorded")


async def record_line(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    number: str,
    call_sid: str,
    seconds: float,
    paid_by: PaidBy,
    provider: str = "twilio",
) -> None:
    """Count the reported duration, including calls that ended before streaming."""
    minutes = started_minutes(seconds)
    if minutes == 0:
        return
    try:
        async with sessions.begin() as database:
            await set_tenant_scope(database, tenant_id)
            call_id = await database.scalar(
                select(Call.id).where(
                    Call.tenant_id == tenant_id, Call.provider_call_id == call_sid
                )
            )
            await save_usage(
                database,
                [
                    usage_row(
                        tenant_id,
                        call_id,
                        "phone",
                        line_key(number) if provider == "twilio" else "telnyx:line",
                        float(minutes),
                        paid_by=paid_by,
                        source="estimate",
                        ref=call_sid,
                        check_after=datetime.now(UTC) + FIRST_CHECK_AFTER,
                    )
                ],
            )
    except Exception:
        logger.warning("call_line_not_recorded")


def text_row(
    tenant_id: UUID,
    direction: Literal["in", "out"],
    number: str,
    segments: int,
    sid: str | None,
    paid_by: str,
    *,
    provider: str = "twilio",
    priced: tuple[float, str] | None = None,
) -> CallUsage:
    """One text, priced when the carrier reports the charge. `number` is the recipient
    of a text sent, and the clinic's number for one received."""
    if provider == "telnyx":
        return usage_row(
            tenant_id,
            None,
            "text",
            f"telnyx:sms:{direction}",
            float(segments),
            paid_by=paid_by,
            source="provider" if priced else "estimate",
            ref=sid,
            priced=priced,
            check_after=datetime.now(UTC) + FIRST_CHECK_AFTER if sid and not priced else None,
        )
    cost = text_cost(number, segments)
    return usage_row(
        tenant_id,
        None,
        "text",
        text_key(direction, number),
        float(segments),
        paid_by=paid_by,
        source="estimate",
        ref=sid,
        check_after=datetime.now(UTC) + FIRST_CHECK_AFTER if sid else None,
        priced=None if cost is None else (cost, "USD"),
    )


async def record_usage(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, rows: Sequence[CallUsage]
) -> None:
    """Best effort, in the clinic's scope: a lost row never costs anyone their message."""
    if not rows:
        return
    try:
        async with sessions.begin() as database:
            await set_tenant_scope(database, tenant_id)
            await save_usage(database, rows)
    except Exception:
        logger.warning("usage_not_recorded")
