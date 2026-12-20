from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.ai.engine import Done
from app.ai.llm.base import LLMCreditsError, LLMInvalidResponseError, ToolCall, Usage
from app.ai.llm.gateway import ModelGateway
from app.ai.prompts import prompt_parts
from app.ai.tools.appointments import BookInput
from app.ai.usage import record_turn
from app.conversation.manager import ConversationStateManager
from app.conversation.state import ConversationState
from app.core.errors import ConflictError
from app.safety import handover
from tests.test_booking_for_someone_else import RAO, flow, propose, session, state
from tests.test_engine import conversation, engine, turn
from tests.test_llm_stream import REQUEST, collect, openrouter, sse
from tests.test_voice_transfer import call, clinic, voice_engine
from tests.test_voice_transfer import turn as voice_turn


@pytest.mark.parametrize("channel", ["voice", "sms", "test"])
@pytest.mark.parametrize(
    "words",
    [
        "What's your address?",
        "क्लिनिक का पता क्या है?",
        "Aapka address kya hai?",
        "તમારું સરનામું શું છે?",
        "¿Cuál es su dirección?",
        "Quelle est votre adresse ?",
        "Wie lautet Ihre Adresse?",
        "Qual é o seu endereço?",
    ],
)
async def test_configured_public_address_even_without_credits(channel: str, words: str) -> None:
    built, model = engine(LLMCreditsError("unavailable"))
    made, current = conversation(channel)
    made.configuration.clinic.address = "10 Example Road"
    _, done = await turn(built, made, current, words)
    assert done.reply == "10 Example Road" and not model.requests


async def test_complex_request_is_not_replaced_by_address() -> None:
    built, model = engine("One question first.")
    made, current = conversation()
    made.configuration.clinic.address = "10 Example Road"
    await turn(built, made, current, "What's your address and can I cancel Friday?")
    assert len(model.requests) == 1


async def test_accepted_time_survives_name_and_reload_until_corrected() -> None:
    made, current, caller = flow(), state("hi"), session()
    times = [
        {"provider_id": str(RAO), "starts_at": "2030-01-07T17:30:00Z", "when": "कल शाम साढ़े पाँच बजे"},
        {"provider_id": str(RAO), "starts_at": "2030-01-07T17:00:00Z", "when": "कल शाम पाँच बजे"},
    ]
    current.active_flow_state.offered_slots = times
    current.last_agent_response = "कल शाम साढ़े पाँच बजे ठीक रहेगा?"
    await made.before_turn(caller, current, "हाँ")
    await made.before_turn(caller, current, "मेरा नाम रीना है")
    current = ConversationState.model_validate_json(current.model_dump_json())
    wrong = BookInput(provider_id=RAO, starts_at=datetime(2030, 1, 7, 17, tzinfo=UTC))
    result = await made.propose(caller, current, "book_appointment", wrong)
    assert result.model_dump()["status"] == "different_slot_selected"
    assert current.chosen_slot == times[0]
    assert current.appointment_operation is None
    assert "17:30" in prompt_parts(conversation()[0], current)[1]
    await made.before_turn(caller, current, "नहीं, कल शाम पाँच बजे")
    assert current.chosen_slot is None
    current.last_agent_response = "कल शाम पाँच बजे या कल शाम साढ़े पाँच बजे?"
    await made.before_turn(caller, current, "हाँ")
    assert current.chosen_slot is None


async def test_cut_off_confirmation_requires_a_fresh_readback() -> None:
    made, current = flow(), state()
    proposal = await propose(made, current)
    current.reply_cut_off = True
    ConversationStateManager.process_caller_utterance(current, "yes")
    reply = await made.before_turn(session(), current, "yes")
    assert reply and reply.response == proposal["say"]
    cast(AsyncMock, made.appointments.book).assert_not_awaited()
    assert current.awaiting_confirmation


async def test_conflict_never_becomes_a_completed_booking() -> None:
    made, current = flow(), state()
    await propose(made, current)
    cast(AsyncMock, made.appointments.book).side_effect = ConflictError()
    await made.before_turn(session(), current, "yes")
    assert current.appointment_operation.status == "failed"
    assert not current.booked_this_call
    await made.before_turn(session(), current, "yes")
    cast(AsyncMock, made.appointments.book).assert_awaited_once()


async def test_emergency_overrides_transfer_offer() -> None:
    made, current = call(clinic())
    handover.offer(current, None, "staff")
    _, _, done = await voice_turn(voice_engine("unused"), made, current, "Yes, he is not breathing")
    assert done.outcome == "safety" and current.safety_state.is_emergency


async def test_duplicate_tool_requests_share_one_result_with_distinct_call_ids() -> None:
    built, model = engine(
        [ToolCall("a", "list_providers", {}), ToolCall("b", "list_providers", {})], "Dr Rao."
    )
    _, done = await turn(built, *conversation(), "Who is available?")
    assert done.tools == ("list_providers",)
    assert [getattr(t, "call_id", "") for t in model.requests[-1].turns[-2:]] == ["a", "b"]


async def test_unconfirmed_success_is_never_streamed() -> None:
    made, current = call(clinic())
    current.active_flow_state.offered_slots = [{"when": "Friday at five"}]
    lines, _, _ = await voice_turn(
        voice_engine("You're booked.", "Which time works?"), made, current, "Friday"
    )
    assert lines == ["Which time works?"]


async def test_credit_error_inside_http_success_never_retries() -> None:
    count = 0

    def denied(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return sse({"error": {"code": 402}})

    provider = openrouter(denied)
    try:
        gateway = ModelGateway(provider, fallback=provider, pause_seconds=0)
        with pytest.raises(LLMCreditsError):
            await collect(gateway.stream(REQUEST))
        assert count == 1
    finally:
        await provider.close()


@pytest.mark.parametrize("finish", [None, "length"])
async def test_incomplete_tool_stream_never_executes(finish: str | None) -> None:
    tool = {"index": 0, "function": {"name": "transfer_to_staff", "arguments": "{}"}}
    choice = {"delta": {"tool_calls": [tool]}, "finish_reason": finish}

    def respond(_: httpx.Request) -> httpx.Response:
        return sse({"choices": [choice]})

    provider = openrouter(respond)
    try:
        with pytest.raises(LLMInvalidResponseError):
            await collect(provider.stream(REQUEST))
    finally:
        await provider.close()


async def test_usage_includes_checks_without_counting_cache_twice() -> None:
    database = MagicMock()
    sessions = MagicMock()
    sessions.begin.return_value.__aenter__.return_value = database
    made, _ = conversation("voice")
    result = Done("answered", "", usage=Usage(100, 8, 40, 0.02), checks=Usage(20, 3, 6, 0.001))
    with patch("app.ai.usage.set_tenant_scope", new=AsyncMock()):
        await record_turn(sessions, made, result)
    row = database.add.call_args.args[0]
    assert (row.input_tokens, row.output_tokens, row.cached_tokens) == (120, 11, 46)
    assert (row.cost_usd, row.checks_cost_usd) == (0.02, 0.001)


@pytest.mark.parametrize(
    "line",
    [
        "Five is already booked.",
        "Would you like me to get that booked?",
        "Esa hora ya está reservada.",
    ],
)
async def test_availability_wording_survives(line: str) -> None:
    built, _ = engine(line)
    made, current = conversation()
    if line.startswith("Esa"):
        current.language_state.primary_language = "es"
    _, done = await turn(built, made, current, "Any availability?")
    assert line in done.reply


@pytest.mark.parametrize(
    "line",
    [
        "I've booked your brother for half past five.",
        "Your brother is already booked.",
        "I scheduled your second visit.",
        "Your booking has been moved.",
    ],
)
async def test_prior_booking_does_not_license_a_second_success(line: str) -> None:
    built, _ = engine(line, "What time works?")
    made, current = conversation()
    current.booked_this_call = ["earlier"]
    _, done = await turn(built, made, current, "What about my brother?")
    assert line not in done.reply and "booked your brother" not in done.reply


async def test_unheard_confirmation_is_bounded() -> None:
    made, current = flow(), state()
    await propose(made, current)
    for _ in range(2):
        current.reply_cut_off = True
        ConversationStateManager.process_caller_utterance(current, "yes")
        await made.before_turn(session(), current, "yes")
    assert not current.awaiting_confirmation
    assert not current.appointment_operation
    cast(AsyncMock, made.appointments.book).assert_not_awaited()


async def test_clock_choice_and_spoken_switch() -> None:
    made, current, caller = flow(), state(), session()
    current.active_flow_state.offered_slots = [
        {"provider_id": str(RAO), "starts_at": f"2030-01-07T{time}:00Z", "when": label}
        for time, label in [
            ("17:00", "Monday at 5 p.m."),
            ("17:30", "Monday at 5:30 p.m."),
            ("16:00", "Monday at 4 p.m."),
        ]
    ]
    await made.before_turn(caller, current, "5:30 works")
    assert current.chosen_slot["starts_at"].endswith("17:30:00Z")
    await made.before_turn(caller, current, "actually four PM")
    assert current.chosen_slot["starts_at"].endswith("16:00:00Z")


async def test_moving_requires_the_selected_time() -> None:
    from uuid import uuid4

    from app.ai.tools.appointments import RescheduleInput

    made, current, caller = flow(), state(), session()
    caller.allowed_tools.add("reschedule_appointment")
    current.chosen_slot = {
        "provider_id": str(RAO),
        "starts_at": "2030-01-07T17:30:00Z",
        "when": "5:30 PM",
    }
    cast(MagicMock, made.appointments).get = AsyncMock(
        return_value=MagicMock(
            status="booked",
            starts_at=datetime(2030, 1, 7, 16, tzinfo=UTC),
            provider_id=RAO,
            version=1,
        )
    )
    wrong = RescheduleInput(appointment_id=uuid4(), starts_at=datetime(2030, 1, 7, 17, tzinfo=UTC))
    result = await made.propose(caller, current, "reschedule_appointment", wrong)
    assert result.model_dump()["status"] == "different_slot_selected"
    assert not current.appointment_operation


async def test_long_text_uses_only_redacted_uncovered_turns_and_keeps_summary_on_failure() -> None:
    from app.ai.memory import Summary

    built, _ = engine("Please tell me more.", "You can also leave a message.")
    made, current = conversation()
    quick = MagicMock()
    quick.generate_structured = AsyncMock(
        return_value=Summary(summary="Wants a Friday appointment.")
    )
    built.text_summarizer = quick
    for number in range(25):
        current.append_transcript_turn(
            "caller" if number % 2 else "agent", f"Detail {number} person@example.com"
        )
    await turn(built, made, current, "Can you help me with something else?")
    assert current.summarized_through == 10
    payload = quick.generate_structured.await_args.args[0].messages[-1].content
    assert (
        "Detail 9" in payload and "Detail 10" not in payload and "person@example.com" not in payload
    )
    saved = ConversationState.model_validate_json(current.model_dump_json())
    assert saved.earlier_summary == "Wants a Friday appointment."
    for number in range(10):
        saved.append_transcript_turn("caller", f"Question {number}")
    quick.generate_structured.side_effect = TimeoutError()
    _, done = await turn(built, made, saved, "What else can I do?")
    assert done.reply == "You can also leave a message."
    assert saved.summarized_through == 10 and saved.earlier_summary == current.earlier_summary
