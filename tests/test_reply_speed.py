"""Fewer model calls per reply: free times found by a lookup are said by the server, not
read out by a second model answer (about a second and a half on a call). No database,
model or provider is used; the model is scripted."""

from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import BaseModel

from app.ai.engine import Done, Engine, Event, Say
from app.ai.identity import ContactIdentity
from app.ai.llm.base import ToolCall
from app.ai.session import Session
from app.ai.tools.appointments import AppointmentFlow, NoInput, Outcome, times_offer
from app.ai.tools.registry import Tool, ToolRegistry
from app.ai.wording import spoken
from app.conversation.manager import ConversationStateManager
from app.safety.engine import SafetyEngine
from app.settings.defaults import default_settings
from tests.fake_llm import ScriptedModel, Step

OFFER = "Dr Rao is free tomorrow at 10 a.m., or tomorrow at 10:30 a.m. Which would suit you?"


class NoFlow:
    async def before_turn(self, *_: Any) -> None:
        return None


def call_session(channel: str = "voice") -> Session:
    settings = default_settings("Sunrise Clinic")
    return Session(
        uuid4(),
        uuid4(),
        cast(Any, channel),
        uuid4(),
        settings,
        settings.receptionist.allowed_tools,
        provider_call_id="CA" + "0" * 32 if channel == "voice" else None,
    )


def engine(*steps: Step) -> tuple[Engine, ScriptedModel]:
    async def slots(*_: Any) -> BaseModel:
        return Outcome(status="available", items=[{"when": "x"}], offer=OFFER)

    async def providers(*_: Any) -> BaseModel:
        return Outcome(status="ok", items=[{"name": "Dr Rao"}])

    registry = ToolRegistry(
        [
            Tool("check_availability", "Free times.", NoInput, slots),
            Tool("list_providers", "Doctors.", NoInput, providers),
        ]
    )
    model = ScriptedModel(*steps)
    built = Engine(
        model,
        registry,
        cast(AppointmentFlow, NoFlow()),
        SafetyEngine(),
        cast(ContactIdentity, None),
    )
    return built, model


async def turn(built: Engine, session: Session, said: str) -> tuple[list[Event], Done]:
    state = ConversationStateManager.create_initial_state(
        session.conversation_id, session.tenant_id, "CA" + "0" * 32
    )
    ConversationStateManager.process_caller_utterance(state, said)
    events = [event async for event in built.run(session, state, said)]
    done = events[-1]
    assert isinstance(done, Done)
    return events, done


@pytest.mark.asyncio
async def test_free_times_are_said_without_a_second_model_answer() -> None:
    built, model = engine([ToolCall("c1", "check_availability", {})], "never asked for")
    events, done = await turn(built, call_session(), "Anything tomorrow morning?")
    assert [event.text for event in events if isinstance(event, Say)] == [OFFER]
    assert len(model.requests) == 1 and done.steps == 1 and done.outcome == "answered"


@pytest.mark.asyncio
async def test_with_another_lookup_in_the_same_step_the_model_answers() -> None:
    built, model = engine(
        [ToolCall("c1", "list_providers", {}), ToolCall("c2", "check_availability", {})],
        "Dr Rao has ten or half past ten tomorrow.",
    )
    events, _ = await turn(built, call_session(), "Who is free tomorrow and what does it cost?")
    assert len(model.requests) == 2
    assert [event.text for event in events if isinstance(event, Say)] == [
        "Dr Rao has ten or half past ten tomorrow."
    ]


def test_the_offer_is_for_calls_with_a_known_doctor() -> None:
    voice = call_session()
    assert times_offer(voice, "en", "Dr Rao", ["tomorrow at 10 a.m."]) == spoken(
        "en", "times_one", provider="Dr Rao", first="tomorrow at 10 a.m."
    )
    two = times_offer(voice, "gu", "Dr Rao", ["a", "b"])
    assert two == spoken("gu", "times_two", provider="Dr Rao", first="a", second="b")
    # A text can say more; no name, nothing to say.
    assert times_offer(call_session("sms"), "en", "Dr Rao", ["a"]) == ""
    assert times_offer(voice, "en", "", ["a"]) == ""
    assert times_offer(voice, "en", "Dr Rao", []) == ""


def test_request_marks_match_where_requests_match_and_say_nothing() -> None:
    from app.ai.llm.openrouter import _mark  # pyright: ignore[reportPrivateUsage]

    system = {"role": "system", "content": "You are the receptionist."}
    asked = {"role": "user", "content": "Do you have parking?"}
    assert _mark(system) == _mark(dict(system))
    assert _mark(asked) != _mark({**asked, "content": "Do you have parking"})
    assert "parking" not in _mark(asked) and len(_mark(asked)) == 6
