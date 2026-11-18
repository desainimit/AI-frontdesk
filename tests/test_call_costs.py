"""What a call or text costs: prices, phone minutes, text segments and the speech meter."""

import asyncio
from datetime import date
from uuid import uuid4

import pytest

from app.platform.prices import (
    dollars,
    phone_lines,
    price,
    recognition_key,
    text_cost,
    text_segments,
    voice_key,
)
from app.voice.usage import (
    PhoneUse,
    metered_recognition,
    metered_voice,
    start_metering,
    text_row,
    usage_rows,
)
from tests.fake_stt import MockSTTProvider
from tests.fake_tts import MockTTSProvider

DAY = date(2026, 11, 4)


def test_models_find_their_price() -> None:
    assert recognition_key("deepgram", "nova-3", "en") == "deepgram:nova-3"
    assert recognition_key("deepgram", "nova-3", "multi") == "deepgram:nova-3:multi"
    assert recognition_key("deepgram", "flux-general-multi") == "deepgram:flux:multi"
    assert voice_key("elevenlabs", "eleven_flash_v2_5") == "elevenlabs:flash"
    assert voice_key("elevenlabs", "eleven_multilingual_v2") == "elevenlabs:multilingual"
    assert voice_key("sarvam", "bulbul:v4-flash") == "sarvam:bulbul:v4-flash"
    # A minute of Nova-3, and 1,000 Flash characters, at list price.
    assert price("recognition", "deepgram:nova-3", 60, DAY) == pytest.approx((0.0077, "USD"))
    assert price("voice", "elevenlabs:flash", 1000, DAY) == pytest.approx((0.04, "USD"))
    assert price("voice", "elevenlabs:unknown-model", 1000, DAY) is None


def test_rupee_prices_stay_in_rupees_and_launch_prices_end() -> None:
    assert price("recognition", "sarvam", 60, DAY) == pytest.approx((0.49, "INR"))
    assert price("voice", "sarvam:bulbul:v4-flash", 10_000, DAY) == pytest.approx((10, "INR"))
    after = date(2026, 11, 13)
    assert price("voice", "sarvam:bulbul:v4-flash", 10_000, after) == pytest.approx((20, "INR"))
    assert dollars(94.64, "INR", 94.64) == pytest.approx(1.0)
    assert dollars(2.5, "USD", 94.64) == 2.5


def test_phone_minutes_are_billed_whole_and_only_known_lines_are_priced() -> None:
    assert phone_lines("+14155550100", 61) == [("twilio:local", 2), ("twilio:stream", 2)]
    assert phone_lines("+18885550100", 30) == [("twilio:toll_free", 1), ("twilio:stream", 1)]
    assert phone_lines("+919812345678", 10) == [("twilio:other", 1), ("twilio:stream", 1)]
    assert phone_lines("+14155550100", 0) == []
    assert price("phone", "twilio:other", 1, DAY) is None


def test_texts_are_counted_in_segments() -> None:
    assert text_segments("a" * 160) == 1
    assert text_segments("a" * 161) == 2
    assert text_segments("नमस्ते " * 10) == 1
    assert text_segments("नमस्ते " * 11) == 2
    assert text_cost("+14155550100", 2) == pytest.approx(2 * 0.0125)
    assert text_cost("+919812345678", 1) is None


async def test_the_meter_counts_what_each_service_hears_and_speaks() -> None:
    meter = start_metering()
    heard = metered_recognition(MockSTTProvider(), "deepgram", "nova-3", "multi")
    stream = await heard.create_stream(sample_rate=8000, encoding="linear16")
    await stream.send_audio(b"\x00" * 16_000)  # one second of 8 kHz, 16-bit audio
    await heard.transcribe(b"\x00" * 8_000)
    voice = metered_voice(MockTTSProvider(), "elevenlabs", "eleven_flash_v2_5")
    async for _ in voice.synthesize("Hello there"):
        pass
    assert meter.heard == {"deepgram:nova-3:multi": pytest.approx(1.5)}
    assert meter.spoken == {"elevenlabs:flash": 11}

    meter.voice_paid_by = "clinic"
    sid, stream = "CA" + "1" * 32, "MZ" + "2" * 32
    # The call ran 90 seconds; this stream of it 50 (the first part was another stream).
    phone = PhoneUse("+14155550100", sid, 90, stream, 50, "platform")
    rows = {row.service: row for row in usage_rows(uuid4(), uuid4(), meter, phone)}
    assert set(rows) == {
        "deepgram:nova-3:multi",
        "elevenlabs:flash",
        "twilio:local",
        "twilio:stream",
    }
    line = rows["twilio:local"]
    assert line.units == 2 and line.kind == "phone" and line.ref == sid
    # Priced from the list until Twilio says what it charged.
    assert line.source == "estimate" and line.check_after is not None
    assert rows["twilio:stream"].units == 1 and rows["twilio:stream"].ref == stream
    assert rows["twilio:stream"].source == "measured"
    # The clinic's own voice account is counted and priced, and marked as its own.
    assert rows["elevenlabs:flash"].paid_by == "clinic"
    assert rows["elevenlabs:flash"].cost == pytest.approx(11 * 0.04 / 1000)
    assert rows["deepgram:nova-3:multi"].paid_by == "platform"


def test_texts_both_ways_wait_for_twilio_price() -> None:
    tenant = uuid4()
    sent = text_row(tenant, "out", "+14155550100", 2, "SM" + "3" * 32, "clinic")
    assert (sent.kind, sent.service, sent.units, sent.paid_by) == (
        "text",
        "twilio:sms:out",
        2,
        "clinic",
    )
    assert sent.cost == pytest.approx(2 * 0.0125) and sent.check_after is not None
    received = text_row(tenant, "in", "+919812345678", 1, "SM" + "4" * 32, "platform")
    # Outside the US and Canada only Twilio knows the price; until then it is unpriced.
    assert received.service == "twilio:sms:in:other" and received.cost is None


async def test_a_call_counts_only_its_own_speech() -> None:
    async def call() -> dict[str, int]:
        meter = start_metering()
        voice = metered_voice(MockTTSProvider(), "azure_speech")
        async for _ in voice.synthesize("Hi"):
            pass
        return dict(meter.spoken)

    first, second = await asyncio.gather(asyncio.create_task(call()), asyncio.create_task(call()))
    assert first == second == {"azure_speech": 2}
