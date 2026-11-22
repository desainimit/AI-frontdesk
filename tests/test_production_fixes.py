"""Fixes from the production review (Phase 3): the nearest time to the one asked for, no
second greeting, the platform AI key checked before callers find it refused, voices
outside the administrators' list refused, doctors' locations, and calls that cannot
still be going on shown as ended. No database, model or provider is used."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.ai.engine import greets_again
from app.ai.tools.appointments import AvailabilityInput, around_query, closest_first
from app.ai.tools.registry import listed_in_prompt
from app.appointments.schemas import Slot
from app.calls.service import CallView, settled
from app.conversation.manager import ConversationStateManager
from app.core.errors import ValidationFailedError
from app.integrations.verifiers import Verification
from app.platform.health import PlatformKeyCheck, ai_key_item
from app.settings import service as settings_service
from app.settings.service import SettingsService

FIVE_PM = datetime(2026, 11, 24, 17, 0, tzinfo=UTC)


def slot(hour: int, minute: int = 0) -> Slot:
    starts = FIVE_PM.replace(hour=hour, minute=minute)
    return Slot(starts_at=starts, ends_at=starts + timedelta(minutes=15))


# --- The nearest time


def test_the_time_asked_for_comes_first_and_the_later_of_two_as_near() -> None:
    slots = [slot(16, 30), slot(17, 30), slot(18, 0), slot(15, 0)]
    ordered = closest_first(slots, FIVE_PM)
    assert [s.starts_at.strftime("%H:%M") for s in ordered] == ["17:30", "16:30", "18:00", "15:00"]
    assert closest_first(slots, None) == slots


def test_a_range_ending_at_the_time_asked_is_widened_past_it() -> None:
    command = AvailabilityInput(
        starts_at=FIVE_PM - timedelta(hours=1), ends_at=FIVE_PM, around=FIVE_PM
    )
    query = around_query(command)
    assert query.ends_at >= FIVE_PM + timedelta(hours=1)
    plain = AvailabilityInput(starts_at=FIVE_PM - timedelta(hours=1), ends_at=FIVE_PM)
    assert around_query(plain).ends_at == FIVE_PM


# --- No second greeting


def greeted() -> Any:
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    state.last_agent_response = "Thank you for calling Sunrise Clinic. How can I help?"
    return state


def test_a_greeting_after_the_call_was_greeted_is_not_said() -> None:
    state = greeted()
    for line in ("नमस्ते!", "નમસ્તે, Sunrise Clinic માં સ્વાગત છે.", "Hello there!", "Namaste ji."):
        assert greets_again(state, [], line), line
    # A sentence that starts with a greeting but says more, or asks, stays.
    assert not greets_again(state, [], "Hi, Dr. Shah has time on Monday at ten thirty.")
    assert not greets_again(state, [], "Hello, can I have your name?")
    # Only the first sentence of a reply, and only once the person was greeted.
    assert not greets_again(state, ["Sure."], "नमस्ते!")
    fresh = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    assert not greets_again(fresh, [], "Hello!")


# --- The platform AI key


def key_check(outcome: str, key: str = "sk-test") -> PlatformKeyCheck:
    settings = MagicMock(llm_provider="openrouter", platform_llm_key=SecretStr(key))
    verifier = MagicMock()
    verifier.verify = AsyncMock(return_value=Verification(outcome, "x"))  # type: ignore[arg-type]
    return PlatformKeyCheck(settings, verifier)


@pytest.mark.asyncio
async def test_a_refused_key_is_found_before_a_caller_finds_it() -> None:
    check = key_check("invalid")
    await check.run()
    assert check.state == "rejected"
    item = ai_key_item(check.state)
    assert item is not None and item.status == "problem"


@pytest.mark.asyncio
async def test_a_working_key_an_unreachable_account_and_no_key() -> None:
    for outcome, state, status in (
        ("verified", "ok", "ok"),
        ("unavailable", "unreachable", "warning"),
    ):
        check = key_check(outcome)
        await check.run()
        assert check.state == state
        item = ai_key_item(state)
        assert item is not None and item.status == status
    missing = key_check("verified", key="")
    await missing.run()
    assert missing.state == "not_set"
    assert ai_key_item("unknown") is None  # not checked yet: no line


# --- Voices


@pytest.mark.asyncio
async def test_a_voice_outside_the_allowed_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = AsyncMock(return_value={"A" * 20})
    monkeypatch.setattr(settings_service, "allowed_ids", allowed)
    check = SettingsService._allowed_voice  # pyright: ignore[reportPrivateUsage]
    session = MagicMock()
    await check(session, {"voice_id": ""}, {"voice_id": "A" * 20})
    with pytest.raises(ValidationFailedError):
        await check(session, {"voice_id": ""}, {"voice_id": "B" * 20})
    # Kept from before the list, or none chosen: not refused.
    await check(session, {"voice_id": "B" * 20}, {"voice_id": "B" * 20})
    await check(session, {"voice_id": "B" * 20}, {"voice_id": ""})
    monkeypatch.setattr(settings_service, "allowed_ids", AsyncMock(return_value=set()))
    await check(session, {"voice_id": ""}, {"voice_id": "B" * 20})  # no list: any voice


# --- Doctors' locations


def test_doctors_with_their_locations_need_no_lookup() -> None:
    doctors = [{"id": "1", "name": "Dr. Shah", "specialty": "", "location": "Satellite"}]
    services = [{"id": "s", "name": "Visit", "minutes": 15}]
    located = {"doctors": doctors, "services": services, "locations": ["Satellite", "Bopal"]}
    assert "list_providers" in listed_in_prompt(located)
    unlocated = {**located, "doctors": [{"id": "1", "name": "Dr. Shah", "specialty": ""}]}
    assert "list_providers" not in listed_in_prompt(unlocated)


# --- Calls that cannot still be going on


def call(status: str, *, age: timedelta, started: bool = False) -> CallView:
    now = datetime.now(UTC)
    return CallView(
        id=uuid4(),
        tenant_id=uuid4(),
        phone_number_id=uuid4(),
        provider_call_id="CA" + "0" * 32,
        stream_sid=None,
        status=status,
        created_at=now - age,
        started_at=now - age if started else None,
        ended_at=None,
        received_frames=0,
        sent_frames=0,
        end_reason=None,
    )


def test_calls_that_cannot_still_be_going_on_are_shown_as_ended() -> None:
    now = datetime.now(UTC)
    rang = settled(call("received", age=timedelta(minutes=20)), now)
    assert (rang.status, rang.end_reason) == ("disconnected", "never_connected")
    lost = settled(call("active", age=timedelta(hours=3), started=True), now)
    assert (lost.status, lost.end_reason) == ("disconnected", "lost")
    ringing = call("received", age=timedelta(seconds=30))
    assert settled(ringing, now) == ringing
    going = call("active", age=timedelta(minutes=10), started=True)
    assert settled(going, now) == going
