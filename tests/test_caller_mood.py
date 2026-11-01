"""The receptionist notices how a caller feels: in what she hears, what she is told, and
how she sounds. Everything runs against stand-ins; no model or speech service is called."""

import base64
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.ai.engine import Say
from app.ai.prompts import mood_note, prompt_parts
from app.ai.wording import spoken
from app.conversation.backchannel import says_farewell
from app.conversation.manager import ConversationStateManager
from app.conversation.mood import fresh, heard_mood, note_reading
from app.conversation.state import ConversationState, Mood, SafetyDecision
from app.conversation.store import MemoryConversationStateStore
from app.languages import CODES, pack
from app.safety.classifier import SafetySignal
from app.safety.engine import SafetyEngine
from app.settings.defaults import default_settings
from app.voice.acknowledge import acknowledgement
from app.voice.pipeline import SILENT_FRAME, VoicePipeline
from app.voice.stt.base import TranscriptionResult
from app.voice.tts.azure import AzureTTSProvider
from app.voice.tts.delivery import BRISK, CLEAR, GENTLE, NEUTRAL, WARM, Delivery
from app.voice.tts.elevenlabs import ElevenLabsTTSProvider
from app.voice.tts.sarvam import SarvamTTSProvider
from tests.test_voice_beat import ElevenLabsServer, eleven
from tests.test_voice_latency import ScriptedEngine, receptionist_for, started_pipeline
from tests.voice_sim import Line, TimedTTS

KEY = SecretStr("key")


def call(*said: str, enabled: bool = True) -> ConversationState:
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    state.mood_state.enabled = enabled
    for words in said:
        ConversationStateManager.process_caller_utterance(state, words)
    return state


def silent_frames(line: Line) -> int:
    payloads = (m["media"]["payload"] for _, m in line.sent if m.get("event") == "media")
    return sum(base64.b64decode(payload) == SILENT_FRAME for payload in payloads)


class HeardTTS(TimedTTS):
    """Notes how each line was asked to be said."""

    def __init__(self) -> None:
        super().__init__(first_byte=0.0, seconds_per_char=0.001)
        self.said: list[tuple[str, Any]] = []

    async def synthesize(
        self,
        text: str,
        voice_id: str | None = None,
        *,
        language: str | None = None,
        delivery: Any = None,
    ) -> AsyncIterator[bytes]:
        self.said.append((text, delivery))
        # Not zeros, which would come out the same as the silence between sentences.
        yield b"\x10\x27" * 160


# --- What she hears ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "mood"),
    [
        ("My father passed away last week", Mood.SAD),
        ("मेरे पिताजी का देहांत हो गया", Mood.SAD),
        ("mere papa guzar gaye", Mood.SAD),
        ("મારા પપ્પા ગુજરી ગયા", Mood.SAD),
        ("mi padre falleció", Mood.SAD),
        ("mon père est décédé", Mood.SAD),
        ("mein Vater ist verstorben", Mood.SAD),
        ("meu pai faleceu", Mood.SAD),
        ("I'm really worried about the results", Mood.WORRIED),
        ("मुझे बहुत चिंता हो रही है", Mood.WORRIED),
        ("mujhe bahut tension ho rahi hai", Mood.WORRIED),
        ("મને બહુ ચિંતા થાય છે", Mood.WORRIED),
        ("I have a bad pain in my knee", Mood.WORRIED),
        ("This is ridiculous, nobody called me back", Mood.UPSET),
        ("यह तीसरी बार है", Mood.UPSET),
        ("estoy harta de esperar", Mood.UPSET),
        ("I don't understand what you mean", Mood.CONFUSED),
        ("समझ नहीं आया", Mood.CONFUSED),
        ("I'm in a hurry, I've got a meeting", Mood.HURRIED),
        ("The scan was all clear, I'm so relieved", Mood.PLEASED),
    ],
)
def test_a_feeling_is_heard_in_every_language(said: str, mood: Mood) -> None:
    assert heard_mood(said) is mood


@pytest.mark.parametrize(
    "said",
    [
        "Book me in for Tuesday at ten",
        "no worries at all",
        "No rush, any day is fine",
        "चिंता की कोई बात नहीं",
        "koi tension nahi",
        "ચિંતા નથી",
        "no se preocupe",
        "keine Sorge",
    ],
)
def test_ordinary_words_and_their_opposites_show_nothing(said: str) -> None:
    assert heard_mood(said) is None


def test_the_deepest_feeling_in_a_sentence_counts() -> None:
    assert heard_mood("My mother died and I'm so angry, this is ridiculous") is Mood.SAD


def test_a_feeling_outlasts_the_sentence_that_showed_it_then_eases() -> None:
    state = call("My husband passed away", "Tuesday please", "Ten o'clock", "Yes", "Asha")
    assert state.mood_state.mood is Mood.SAD
    for words in ("Is it the same doctor?", "And the address?", "Okay then"):
        ConversationStateManager.process_caller_utterance(state, words)
    assert state.mood_state.mood is Mood.NEUTRAL and state.mood_state.eased_from is Mood.SAD
    ConversationStateManager.process_caller_utterance(state, "One more thing")
    assert state.mood_state.eased_from is None


def test_a_weaker_feeling_does_not_replace_a_deeper_one() -> None:
    assert call("I'm so scared", "I'm in a hurry").mood_state.mood is Mood.WORRIED
    assert call("I'm in a hurry", "I'm so scared").mood_state.mood is Mood.WORRIED


def test_thanks_ease_annoyance_but_not_grief() -> None:
    annoyed = call("This is ridiculous", "Oh thank you so much")
    assert annoyed.mood_state.mood is Mood.NEUTRAL
    assert annoyed.mood_state.eased_from is Mood.UPSET
    assert call("My wife died", "Oh thank you so much").mood_state.mood is Mood.SAD


def test_having_to_keep_repeating_yourself_is_upsetting_but_once_is_a_mishearing() -> None:
    line = "I want to move my appointment"
    assert call(line, line).mood_state.mood is Mood.NEUTRAL
    assert call(line, line, line).mood_state.mood is Mood.UPSET
    assert call("Yes", "Yes", "Yes").mood_state.mood is Mood.NEUTRAL


def test_the_models_reading_can_deepen_a_mood_but_never_clear_one() -> None:
    state = call("Could I see someone?")
    note_reading(state, "worried")
    assert state.mood_state.mood is Mood.WORRIED and fresh(state)
    note_reading(state, "neutral")
    note_reading(state, "pleased")
    assert state.mood_state.mood is Mood.WORRIED


def test_switched_off_nothing_is_read_at_all() -> None:
    state = call("My father died, I'm so angry", enabled=False)
    note_reading(state, "sad")
    assert state.mood_state.mood is Mood.NEUTRAL and state.mood_state.current is Mood.NEUTRAL
    assert mood_note(state) is None


@pytest.mark.asyncio
async def test_a_mood_is_never_stored() -> None:
    state = call("My father passed away")
    assert state.mood_state.mood is Mood.SAD
    assert "mood_state" not in state.model_dump()
    assert "sad" not in state.model_dump_json()
    store = MemoryConversationStateStore()
    await store.save(state, 60)
    loaded = await store.get(state.tenant_id, state.call_id)
    assert loaded is not None and loaded.mood_state.mood is Mood.NEUTRAL


# --- The safety model's reading ----------------------------------------------------


@pytest.mark.parametrize("odd", ["furious", 7, None, ["sad"]])
def test_an_odd_feeling_never_costs_the_safety_reading(odd: Any) -> None:
    raw = {"kind": "emergency", "confidence": 0.9, "reason_code": "medical", "feeling": odd}
    signal = SafetySignal.model_validate_json(json.dumps(raw))
    assert signal.feeling == "neutral" and signal.kind == "emergency"


def test_a_reading_without_a_feeling_still_works() -> None:
    assert SafetySignal(kind="none", confidence=0.9, reason_code="none").feeling == "neutral"


@pytest.mark.asyncio
async def test_the_feeling_comes_with_the_safety_check_and_changes_no_decision() -> None:
    class Classifier:
        async def classify(self, utterance: str, context_hint: str) -> SafetySignal:
            return SafetySignal(kind="none", confidence=0.9, reason_code="none", feeling="sad")

    state = call("It has been a hard few months for us")
    assert await SafetyEngine(Classifier()).semantic_check(state, "It has been hard") is None
    assert state.mood_state.mood is Mood.SAD
    assert state.safety_state.decision == SafetyDecision.CONTINUE


# --- What she says first -----------------------------------------------------------


def test_a_hurting_caller_hears_kind_words_once_never_okay() -> None:
    first = acknowledgement("en", "my father died", 0, None, Mood.SAD, fresh=True)
    assert first in pack("en").comfort["sad"]
    assert acknowledgement("en", "Tuesday please", 1, first, Mood.SAD, fresh=False) is None


def test_the_kind_words_are_in_the_callers_language() -> None:
    line = acknowledgement("gu", "મારા પપ્પા ગુજરી ગયા", 0, None, Mood.SAD, fresh=True)
    assert line in pack("gu").comfort["sad"]


def test_other_moods_and_no_mood_keep_the_usual_acknowledgement() -> None:
    assert acknowledgement("en", "Tuesday", 0, None) in pack("en").acks
    assert acknowledgement("en", "Tuesday", 0, None, Mood.HURRIED, fresh=True) in pack("en").acks
    # Switched off: as before.
    assert acknowledgement("en", "my chest hurts", 0, None) is None


@pytest.mark.parametrize("code", CODES)
def test_every_language_can_comfort_and_a_gentle_goodbye_ends_the_call(code: str) -> None:
    words = pack(code)
    assert set(words.comfort) == {"worried", "sad", "upset"}
    assert all(len(lines) == 2 and all(lines) for lines in words.comfort.values())
    # Only the last sentence of a reply is checked for a goodbye.
    assert says_farewell(spoken(code, "farewell_gentle"))


# --- What the model is told --------------------------------------------------------


def turn_context(state: ConversationState) -> tuple[str, str]:
    session = MagicMock(
        configuration=default_settings("Lotus Clinic"), channel="voice", contact=None, line=None
    )
    session.directory = None
    return prompt_parts(session, state)


def test_the_model_is_told_how_they_seem_in_the_part_that_changes() -> None:
    state = call("I'm really worried about my mother")
    state.mood_state.comforted_with = "Oh, I'm sorry to hear that."
    fixed, changing = turn_context(state)
    assert '"mood": "worried"' in changing and "already_said_for_you" in changing
    assert '"mood": "worried"' not in fixed


def test_a_calm_caller_gets_no_note_and_an_eased_one_gets_no_more_apologies() -> None:
    assert mood_note(call("Book me in for Tuesday")) is None
    note = mood_note(call("This is ridiculous", "Thank you so much"))
    assert note is not None and note["mood"] == "was upset"


# --- How she sounds ----------------------------------------------------------------


def test_elevenlabs_says_each_sentence_its_own_way_inside_its_limits() -> None:
    provider = ElevenLabsTTSProvider(KEY, speed="normal")
    settings = provider._settings  # pyright: ignore[reportPrivateUsage]
    assert settings(NEUTRAL) == provider.voice_settings
    gentle = settings(GENTLE)
    assert gentle["stability"] == GENTLE.stability and gentle["speed"] == 0.75
    assert gentle["similarity_boost"] == provider.voice_settings["similarity_boost"]
    slowest = ElevenLabsTTSProvider(KEY, speed="slow")._settings(GENTLE)  # pyright: ignore[reportPrivateUsage]
    fastest = ElevenLabsTTSProvider(KEY, speed="very_fast")._settings(  # pyright: ignore[reportPrivateUsage]
        Delivery("x", pace=1.5)
    )
    assert slowest["speed"] == 0.7 and fastest["speed"] == 1.2


@pytest.mark.asyncio
async def test_the_settings_go_with_the_sentence_on_a_shared_socket() -> None:
    server = ElevenLabsServer()
    socket = eleven(server)
    _ = [chunk async for chunk in socket.speak("First.", {"stability": 0.2})]
    _ = [chunk async for chunk in socket.speak("Second.")]
    await socket.close()
    opened = [
        message["voice_settings"]
        for message in map(json.loads, server.socket.sent)
        if "voice_settings" in message
    ]
    assert opened == [{"stability": 0.2}, {"stability": 0.5}]


def test_bulbul_is_sent_a_pace_and_nothing_it_might_refuse() -> None:
    provider = SarvamTTSProvider(KEY)
    base = provider._pace  # pyright: ignore[reportPrivateUsage]
    config = json.loads(
        provider._messages("નમસ્તે", "gu-IN", "pooja_gu_customer", 0.89)[0]  # pyright: ignore[reportPrivateUsage]
    )["data"]
    assert base == 0.95 and config["pace"] == 0.89
    assert not {"temperature", "pitch", "loudness"} & set(config)


@pytest.mark.asyncio
async def test_bulbul_slows_for_a_gentle_line_on_rest_and_keeps_its_pace_otherwise() -> None:
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"audios": ["AAAA"]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    provider = SarvamTTSProvider(KEY, client=client, streaming=False)
    for delivery in (GENTLE, NEUTRAL, BRISK):
        _ = [c async for c in provider.synthesize("जी", language="hi", delivery=delivery)]
    await client.aclose()
    assert [body["pace"] for body in bodies] == [0.89, 0.95, 1.02]


async def azure_ssml(delivery: Delivery, text: str = "Sorry & thanks") -> str:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return httpx.Response(200, content=b"\x00\x00")

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    provider = AzureTTSProvider(KEY, client=client)
    _ = [c async for c in provider.synthesize(text, language="en", delivery=delivery)]
    await client.aclose()
    return sent[0]


@pytest.mark.asyncio
async def test_azure_gets_a_style_and_a_rate_in_well_formed_ssml() -> None:
    ssml = await azure_ssml(GENTLE)
    assert '<mstts:express-as style="empathetic">' in ssml
    assert 'rate="-25%"' in ssml and "Sorry &amp; thanks" in ssml
    assert "xmlns:mstts='https://www.w3.org/2001/mstts'" in ssml
    plain = await azure_ssml(NEUTRAL)
    assert "express-as" not in plain and 'rate="-20%"' in plain


@pytest.mark.asyncio
async def test_the_same_words_said_differently_are_kept_apart() -> None:
    from app.voice.phrases import MemoryPhraseCache

    phrases = MemoryPhraseCache()
    tts = HeardTTS()
    pipeline = await started_pipeline(Line(), tts, phrases=phrases)
    try:
        for delivery in (NEUTRAL, GENTLE, NEUTRAL, GENTLE):
            speech = await pipeline.prepare("Mm,", cache=True, delivery=delivery)
            _ = [frame async for frame in speech.frames()]
            await speech._task  # pyright: ignore[reportPrivateUsage]
    finally:
        await pipeline.close()
    assert [delivery for _, delivery in tts.said] == [NEUTRAL, GENTLE]


async def reply_to(
    said: str, *script: str, enabled: bool = True
) -> tuple[Any, HeardTTS, Line, VoicePipeline]:
    line, tts = Line(), HeardTTS()
    receptionist = receptionist_for(ScriptedEngine([(0.3, Say(text)) for text in script]))
    receptionist.state.mood_state.enabled = enabled
    ConversationStateManager.process_caller_utterance(receptionist.state, said)
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    await receptionist.reply(TranscriptionResult(said, True))
    return receptionist, tts, line, pipeline


@pytest.mark.asyncio
async def test_a_grieving_caller_hears_kindness_at_once_then_a_gentle_reply() -> None:
    receptionist, tts, line, pipeline = await reply_to(
        "My father passed away", "I'm so sorry about your father.", "I'll let the team know."
    )
    await pipeline.close()
    comfort, *reply = tts.said
    assert comfort == (pack("en").comfort["sad"][0], GENTLE)
    assert reply == [
        ("I'm so sorry about your father.", GENTLE),
        ("I'll let the team know.", GENTLE),
    ]
    assert receptionist.state.mood_state.comforted_with == comfort[0]
    # The comfort line is not part of what the model believes it said.
    assert receptionist.state.transcript_turns[-1].text == " ".join(text for text, _ in reply)
    receptionist.metrics.record_caller_mood.assert_called_once_with("sad")
    # Three lines, two breaths between them.
    silence = silent_frames(line)
    assert silence == 2 * round(GENTLE.beat / 0.02)


@pytest.mark.asyncio
async def test_a_first_clause_gets_no_breath_after_it() -> None:
    _, _, line, pipeline = await reply_to(
        "I'm worried about my knee", "Oh no, that sounds really sore,", "and I'd like to help."
    )
    await pipeline.close()
    silence = silent_frames(line)
    # After the kind words only, not inside the sentence.
    assert silence == round(GENTLE.beat / 0.02)


@pytest.mark.asyncio
async def test_switched_off_every_line_is_said_as_before() -> None:
    receptionist, tts, _, pipeline = await reply_to(
        "My father died", "I'm sorry to hear that.", enabled=False
    )
    await pipeline.close()
    assert tts.said == [("I'm sorry to hear that.", NEUTRAL)]
    receptionist.metrics.record_caller_mood.assert_not_called()


@pytest.mark.parametrize(("reason", "expected"), [("chest", CLEAR), ("self_harm", GENTLE)])
def test_an_emergency_is_said_clearly_and_a_crisis_gently(reason: str, expected: Delivery) -> None:
    receptionist = receptionist_for(ScriptedEngine([]))
    receptionist.state.mood_state.enabled = True
    receptionist.state.safety_state.decision = SafetyDecision.EMERGENCY_PROTOCOL
    receptionist.state.safety_state.reason = reason
    assert receptionist._delivery() == expected  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("mood", "key", "delivery"),
    [(Mood.SAD, "farewell_gentle", GENTLE), (Mood.NEUTRAL, "farewell", WARM)],
)
@pytest.mark.asyncio
async def test_goodbye_fits_how_the_call_went(mood: Mood, key: str, delivery: Delivery) -> None:
    line, tts = Line(), HeardTTS()
    receptionist = receptionist_for(ScriptedEngine([]))
    receptionist.session = MagicMock(configuration=default_settings("Lotus Clinic"))
    receptionist._end_call = MagicMock(side_effect=_nothing)  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    receptionist.state.mood_state.enabled = True
    receptionist.state.mood_state.mood = mood
    pipeline = await started_pipeline(line, tts)
    receptionist.pipeline = pipeline
    await receptionist._goodbye()  # pyright: ignore[reportPrivateUsage]
    await pipeline.close()
    assert tts.said == [(spoken("en", key, clinic="Lotus Clinic", name=""), delivery)]


async def _nothing(_: str) -> None:
    return None
