"""A new booking asks the kind of visit first, then shows which doctors are free."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from app.ai.tools.appointments import AppointmentFlow, AvailabilityInput, BookInput
from app.appointments.schemas import Slot
from app.conversation.manager import ConversationStateManager

RAO, SHAH = UUID(int=1), UUID(int=2)
DOCTORS = [
    {"id": str(RAO), "name": "Dr. Rao", "specialty": "general"},
    {"id": str(SHAH), "name": "Dr. Shah", "specialty": "skin"},
]
START = datetime(2030, 1, 7, 9, tzinfo=UTC)


def slot(hours: int) -> Slot:
    begins = START + timedelta(hours=hours)
    return Slot(starts_at=begins, ends_at=begins + timedelta(minutes=15))


def flow(free: dict[UUID, list[Slot]]) -> AppointmentFlow:
    made = AppointmentFlow.__new__(AppointmentFlow)
    made.availability = MagicMock(
        slots_for_each=AsyncMock(return_value=free),
        slots=AsyncMock(return_value=free.get(RAO, [])),
    )
    made.appointments = MagicMock(list=AsyncMock(return_value=[]))
    return made


def session(doctors: list[dict[str, Any]] = DOCTORS) -> Any:
    made = MagicMock(directory={"doctors": doctors}, channel="sms", writes=True)
    made.configuration.clinic.timezone = "UTC"
    return made


def state() -> Any:
    return ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA1")


def ask(**fields: Any) -> AvailabilityInput:
    return AvailabilityInput(starts_at=START, ends_at=START + timedelta(days=7), **fields)


async def test_a_new_booking_asks_the_kind_of_visit_first_and_once() -> None:
    current, made = state(), flow({RAO: [slot(1)]})
    first = await made.slots(session(), current, ask())
    assert first.model_dump()["status"] == "ask_visit_type"
    cast(AsyncMock, made.availability.slots_for_each).assert_not_awaited()
    # Asked once: a second call without it goes on rather than holding the caller up.
    second = await made.slots(session(), current, ask())
    assert second.model_dump()["status"] != "ask_visit_type"


async def test_moving_an_appointment_is_not_asked_the_kind_of_visit() -> None:
    current, made = state(), flow({RAO: [slot(1)]})
    result = await made.slots(session(), current, ask(provider_id=RAO, moving=True))
    assert result.model_dump()["status"] == "available"


async def test_the_caller_hears_which_doctors_are_free_before_choosing() -> None:
    current, made = state(), flow({RAO: [slot(5)], SHAH: [slot(1), slot(2)]})
    result = (await made.slots(session(), current, ask(visit_type="new_patient"))).model_dump()
    assert result["status"] == "doctors_available"
    # Soonest free first, each with their nearest times, ready to book.
    assert [item["doctor"] for item in result["items"]] == ["Dr. Shah", "Dr. Rao"]
    assert len(result["items"][0]["free"]) == 2 and result["items"][0]["free"][0]["starts_at"]
    assert current.visit_type == "new_patient" and current.doctor_settled
    assert len(current.active_flow_state.offered_slots) == 3


async def test_only_free_doctors_are_read_out() -> None:
    current, made = state(), flow({RAO: [], SHAH: [slot(1)]})
    result = (await made.slots(session(), current, ask(visit_type="other"))).model_dump()
    assert result["status"] == "available"
    assert [item["doctor"] for item in result["items"]] == ["Dr. Shah"]


def many(kinds: list[str]) -> list[dict[str, Any]]:
    return [
        {"id": str(UUID(int=index + 1)), "name": f"Dr. {index}", "specialty": kind}
        for index, kind in enumerate(kinds)
    ]


async def test_a_big_clinic_asks_what_kind_of_doctor_before_checking() -> None:
    doctors = many(["General", "General", "Skin", "Skin", "Children"])
    current, made = state(), flow({})
    result = (
        await made.slots(session(doctors), current, ask(visit_type="new_patient"))
    ).model_dump()
    assert result["status"] == "ask_what_kind_of_doctor"
    assert [item["for"] for item in result["items"]] == ["General", "Skin", "Children"]
    cast(AsyncMock, made.availability.slots_for_each).assert_not_awaited()


async def test_the_kind_of_doctor_narrows_the_check() -> None:
    doctors = many(["General", "Skin, hair", "Skin", "Children"])
    current, made = state(), flow({UUID(int=2): [slot(3)], UUID(int=3): [slot(1)]})
    asked = ask(visit_type="new_patient", specialty="skin")
    result = (await made.slots(session(doctors), current, asked)).model_dump()
    checked = cast(AsyncMock, made.availability.slots_for_each).await_args
    assert checked is not None and checked.args[1] == [UUID(int=2), UUID(int=3)]
    assert [item["doctor"] for item in result["items"]] == ["Dr. 2", "Dr. 1"]


async def test_at_most_three_doctors_are_read_out_and_the_rest_counted() -> None:
    doctors = many(["General"] * 6)
    free = {UUID(int=index + 1): [slot(index), slot(index + 1)] for index in range(6)}
    current, made = state(), flow(free)
    result = (await made.slots(session(doctors), current, ask(visit_type="other"))).model_dump()
    assert result["status"] == "doctors_available"
    assert [item.get("doctor") for item in result["items"][:3]] == ["Dr. 0", "Dr. 1", "Dr. 2"]
    assert result["items"][3] == {"more_doctors_free": 3}
    assert all(len(item["free"]) == 2 for item in result["items"][:3])
    # Only what was read out counts as offered.
    assert len(current.active_flow_state.offered_slots) == 6


async def test_nobody_free_offers_other_days_or_a_message() -> None:
    current, made = state(), flow({RAO: [], SHAH: []})
    result = (await made.slots(session(), current, ask(visit_type="follow_up"))).model_dump()
    assert result["status"] == "no_availability"
    assert result["next"] == "offer_other_days_or_a_message_for_the_team"


async def test_a_doctor_they_named_is_checked_directly() -> None:
    current, made = state(), flow({RAO: [slot(1)]})
    current.append_transcript_turn("caller", "A follow up with doctor Rao please")
    result = (await made.slots(session(), current, ask(visit_type="follow_up"))).model_dump()
    assert result["status"] == "available" and result["items"][0]["doctor"] == "Dr. Rao"
    cast(AsyncMock, made.availability.slots_for_each).assert_not_awaited()


async def test_a_clinic_with_one_doctor_needs_no_doctor_question() -> None:
    current, made = state(), flow({RAO: [slot(1)]})
    alone = session(DOCTORS[:1])
    result = (await made.slots(alone, current, ask(visit_type="new_patient"))).model_dump()
    assert result["status"] == "available" and result["items"][0]["provider_id"] == str(RAO)


def test_booking_takes_the_visit_type_and_reason() -> None:
    booking = BookInput(
        provider_id=RAO, starts_at=START, visit_type="follow_up", reason="knee check"
    )
    assert booking.visit_type == "follow_up" and booking.reason == "knee check"


async def test_a_time_check_after_listing_their_appointments_is_a_move() -> None:
    current, made = state(), flow({RAO: [slot(1)]})
    current.listed_own_appointments = True
    result = await made.slots(session(), current, ask(provider_id=RAO))
    assert result.model_dump()["status"] == "available"
