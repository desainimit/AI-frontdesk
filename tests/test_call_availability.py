"""Availability follow-ups after an offer, with the real appointment flow and scripted replies."""

from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from app.ai.engine import Engine
from app.ai.llm.base import ToolCall
from app.ai.tools.appointments import AvailabilityInput, WaitlistInput, conflicting_periods
from app.ai.tools.registry import Tool, ToolRegistry
from app.languages import CODES
from app.platform.defaults import product_defaults
from app.platform.health import reply_failures
from app.settings.industries import BusinessType
from tests.test_visit_type_flow import DOCTORS, RAO, START, ask, flow, slot
from tests.test_voice_transfer import call, clinic, turn, voice_engine


def test_mixed_reply_failures_do_not_blame_credentials() -> None:
    detail = reply_failures(12, 2, ["could_not_finish", "llm_timeout"])
    assert "2 of 12" in detail and "too long" in detail and "could not complete" in detail
    assert "Providers" not in detail
    assert "Providers" in reply_failures(10, 2, ["llm_credentials_rejected"])


@pytest.mark.parametrize(
    "words",
    [
        "6 am to 6 pm",
        "6 a.m. or 6 p.m.",
        "6 am sorry I meant 6 pm",
        "6 am, 7 pm",
        "6:30am 6:00pm",
        "6pm",
        "6am 6am",
    ],
)
def test_a_range_correction_or_two_options_are_not_conflicting_periods(words: str) -> None:
    assert conflicting_periods(words, "en") is None


@pytest.mark.parametrize("language", CODES)
def test_conflicting_periods_use_local_clock_words(language: str) -> None:
    prompt = conflicting_periods("6 AM 6 PM", language)
    assert prompt and prompt.endswith("?") and "{" not in prompt
    assert prompt != conflicting_periods("6:30 AM 6:30 PM", language)


def check(**kwargs: object) -> ToolCall:
    return ToolCall(
        "lookup", "check_availability", ask(provider_id=RAO, **kwargs).model_dump(mode="json")
    )


def assistant(*steps: list[ToolCall] | str) -> Engine:
    built = voice_engine(*steps)
    built.flow = flow({RAO: []})
    built.registry = ToolRegistry(
        [
            Tool("check_availability", "Find free times", AvailabilityInput, built.flow.slots),
            Tool("join_waitlist", "Join waiting list", WaitlistInput, built.flow.join_waitlist),
        ]
    )
    return built


@pytest.mark.parametrize("clock", ["6 AM 6 PM", "six p.m., six a.m.", "6:30am 6:30pm"])
async def test_conflicting_periods_after_an_offer_need_clarification(clock: str) -> None:
    session, state = call(clinic())
    session = replace(session, directory={"doctors": DOCTORS[:1]})
    offered = [dict(provider_id=str(RAO), when="9 a.m.", **slot(0).model_dump(mode="json"))]
    state.active_flow_state.offered_slots = offered
    state.last_agent_response = "Dr. Rao is free at 9 a.m."
    state.visit_type = "other"
    built = assistant(*([[check(around=START)]] * 4))
    lines, _, done = await turn(built, session, state, f"Do you have an option about {clock}?")
    assert done.outcome == "answered" and done.steps == 0 and not done.tools
    assert "a.m." in lines[0] and "p.m." in lines[0]
    assert state.active_flow_state.offered_slots == offered and state.chosen_slot is None
    assert not state.safety_state.transfer_offered


@pytest.mark.parametrize("industry", list(BusinessType))
@pytest.mark.parametrize("waitlist", [True, False])
async def test_an_empty_search_does_not_loop_or_offer_a_callback(
    industry: BusinessType, waitlist: bool
) -> None:
    config = product_defaults(industry).settings_for("Test", "UTC", industry)
    config.receptionist.can_book = True
    config.scheduling.waitlist_enabled = waitlist
    session, state = call(config)
    session = replace(session, directory={"doctors": DOCTORS[:1]})
    built = assistant(*([[check(visit_type="other", around=START, service_id=RAO)]] * 4))
    lines, _, done = await turn(built, session, state, "Any openings at six in the evening?")
    assert done.outcome == "answered" and done.steps == 1
    assert done.tools == ("check_availability",)
    assert "another" in lines[0].lower()
    assert ("waiting list" in lines[0]) == waitlist
    cast(AsyncMock, built.flow.availability.slots).assert_awaited_once()


async def test_emergencies_take_precedence_over_time_clarification() -> None:
    session, state = call(clinic())
    state.active_flow_state.offered_slots = [{"when": "9 a.m."}]
    _, _, done = await turn(assistant(), session, state, "I cannot breathe. 6 am 6 pm?")
    assert done.outcome == "safety" and done.steps == 0 and not done.tools


async def test_invalid_availability_arguments_can_be_corrected_but_not_replayed() -> None:
    session, state = call(clinic())
    bad = ToolCall("bad", "check_availability", {"starts_at": "tomorrow"})
    built = assistant(*([[bad]] * 4))
    lines, _, done = await turn(built, session, state, "Is tomorrow evening free?")
    assert done.steps == 2 and done.tools == ("check_availability",)
    assert done.outcome == "answered" and "?" in lines[0]
    assert not state.safety_state.transfer_offered
    fixed = assistant([bad], [check(visit_type="other", around=START)])
    _, _, done = await turn(fixed, session, state, "How about 6 p.m.?")
    assert done.steps == 2 and done.tools == ("check_availability",) * 2
    cast(AsyncMock, fixed.flow.availability.slots).assert_awaited_once()
