"""A caller books for someone else ("for my mother Sita"): the appointment is in that
person's name, under the caller's phone. With no name ("for my mother") the name is
asked; with none said at all, it is the caller's own booking, in every language."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from app.ai.tools.appointments import AppointmentFlow, BookInput
from app.ai.wording import spoken
from app.appointments.schemas import Slot
from app.conversation.for_whom import for_someone_else, only_a_relation
from app.conversation.manager import ConversationStateManager
from app.conversation.state import IdentifierType
from app.languages import CODES, pack

RAO = UUID(int=1)
CALLER, SITA = UUID(int=10), UUID(int=11)
START = datetime(2030, 1, 7, 9, tzinfo=UTC)
SLOT = Slot(starts_at=START, ends_at=START + timedelta(minutes=15))


def flow(booked_for: Any = None, member: UUID | None = SITA) -> AppointmentFlow:
    made = AppointmentFlow.__new__(AppointmentFlow)
    made.availability = MagicMock(slots=AsyncMock(return_value=[SLOT]))
    result = MagicMock(provider_id=RAO, starts_at=START, reference="A-7")
    made.appointments = MagicMock(
        list=AsyncMock(return_value=[]), book=AsyncMock(return_value=result)
    )
    made.identity = MagicMock(
        booked_for=AsyncMock(return_value=booked_for),
        add_family_member=AsyncMock(return_value=member),
    )
    made._provider = AsyncMock(return_value=("Dr. Rao", "UTC"))  # type: ignore[method-assign]
    return made


def session() -> Any:
    made = MagicMock(
        directory={"doctors": [{"id": str(RAO), "name": "Dr. Rao"}]},
        channel="sms",
        writes=True,
        allowed_tools={"book_appointment"},
    )
    made.configuration.clinic.timezone = "UTC"
    made.request.return_value = MagicMock(patient_id=CALLER)
    return made


def state(language: str = "en", *said: str) -> Any:
    made = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA1")
    made.language_state.primary_language = language
    made.identity_state.record_attempt(True, CALLER)
    made.identity_state.identifier_type = IdentifierType.PHONE
    made.visit_type = "new_patient"
    for text in said:
        made.append_transcript_turn("caller", text)
    return made


def book(**fields: Any) -> BookInput:
    return BookInput(provider_id=RAO, starts_at=START, **fields)


async def propose(made: AppointmentFlow, current: Any, **fields: Any) -> dict[str, Any]:
    result = await made.propose(session(), current, "book_appointment", book(**fields))
    return result.model_dump()


async def test_no_one_else_named_books_for_the_caller() -> None:
    current, made = state("en", "Can I get an appointment tomorrow?"), flow()
    result = await propose(made, current)
    assert result["status"] == "confirmation_required"
    assert result["say"].endswith("Shall I book it for you?")
    cast(AsyncMock, made.identity.booked_for).assert_not_awaited()
    await made.before_turn(session(), current, "yes", True)
    booked = cast(AsyncMock, made.appointments.book).await_args
    assert booked is not None and booked.args[1].patient_id == CALLER
    cast(AsyncMock, made.identity.add_family_member).assert_not_awaited()


async def test_a_named_person_is_read_back_and_booked_in_their_name() -> None:
    current = state("en", "I'd like to book for my mother, Sita Desai")
    made = flow(booked_for=(None, "Sita Desai"))
    result = await propose(made, current, patient_name="Sita Desai")
    assert result["status"] == "confirmation_required"
    assert "for Sita Desai" in result["say"]
    direct = await made.before_turn(session(), current, "yes", True)
    added = cast(AsyncMock, made.identity.add_family_member).await_args
    assert added is not None and added.args[2] == "Sita Desai"
    booked = cast(AsyncMock, made.appointments.book).await_args
    assert booked is not None and booked.args[1].patient_id == SITA
    assert direct is not None and "Sita Desai is all booked" in direct.response
    # The next booking on the call is the caller's own again.
    assert current.booking_for is None and not current.asked_who_for


async def test_someone_booked_before_is_found_not_added_twice() -> None:
    current = state("en", "Book my son Aarav in")
    made = flow(booked_for=(SITA, "Aarav Desai"))
    result = await propose(made, current, patient_name="Aarav")
    # Their name as on file.
    assert "for Aarav Desai" in result["say"]
    await made.before_turn(session(), current, "yes", True)
    added = cast(AsyncMock, made.identity.add_family_member).await_args
    assert added is not None and added.args[2] == "Aarav Desai"


async def test_the_callers_own_name_is_their_own_booking() -> None:
    current = state("en", "It's for me, Nimit")
    made = flow(booked_for=None)
    result = await propose(made, current, patient_name="Nimit")
    assert "for Nimit" not in result["say"]
    await made.before_turn(session(), current, "yes", True)
    booked = cast(AsyncMock, made.appointments.book).await_args
    assert booked is not None and booked.args[1].patient_id == CALLER


async def test_a_relation_without_a_name_asks_for_the_name() -> None:
    current, made = state("en", "for my mother"), flow()
    result = await propose(made, current, patient_name="my mother")
    assert result["status"] == "patient_name_needed"
    cast(AsyncMock, made.appointments.book).assert_not_awaited()


async def test_speaking_of_someone_else_is_asked_once_before_booking_as_the_caller() -> None:
    current, made = state("hi", "मेरी माँ के लिए अपॉइंटमेंट चाहिए"), flow()
    first = await propose(made, current)
    assert first["status"] == "ask_who_it_is_for"
    # "It is for me": the model proposes again without a name, and it goes on.
    second = await propose(made, current)
    assert second["status"] == "confirmation_required"


async def test_a_name_from_the_availability_check_is_kept_for_the_booking() -> None:
    current = state("en", "For my daughter Riya")
    current.booking_for = "Riya"
    made = flow(booked_for=(None, "Riya"))
    result = await propose(made, current)
    assert "for Riya" in result["say"]


async def test_nobody_to_book_under_is_not_booked() -> None:
    current = state("en", "for my wife Asha")
    made = flow(booked_for=(None, "Asha"), member=None)
    await propose(made, current, patient_name="Asha")
    direct = await made.before_turn(session(), current, "yes", True)
    cast(AsyncMock, made.appointments.book).assert_not_awaited()
    assert direct is not None and direct.response == spoken("en", "unavailable")


SAID = {
    "en": ("I need an appointment for my daughter", "Can I book for tomorrow morning?"),
    "hi": ("मेरे पापा के लिए अपॉइंटमेंट चाहिए", "मुझे कल का अपॉइंटमेंट चाहिए"),
    "hi-Latn": ("Meri mummy ke liye appointment chahiye", "Mujhe kal ka appointment chahiye"),
    "gu": ("મારી દીકરી માટે એપોઇન્ટમેન્ટ જોઈએ છે", "મારે કાલની એપોઇન્ટમેન્ટ જોઈએ છે"),
    "de": ("Ich möchte einen Termin für meine Tochter", "Ich hätte gern einen Termin morgen"),
    "es": ("Quiero una cita para mi hijo", "Quiero una cita para mañana"),
    "fr": ("Je voudrais un rendez-vous pour ma mère", "Je voudrais un rendez-vous demain"),
    "pt": ("Queria marcar uma consulta para minha filha", "Queria marcar uma consulta amanhã"),
}


@pytest.mark.parametrize("code", sorted(SAID))
def test_every_language_hears_someone_else_and_not_the_caller(code: str) -> None:
    others, own = SAID[code]
    assert for_someone_else(others, code)
    assert not for_someone_else(own, code)


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("en", "my wife"),
        ("hi", "मेरी माँ"),
        ("hi-Latn", "meri mummy"),
        ("gu", "મારા પપ્પા"),
        ("de", "meine Mutter"),
        ("es", "mi hijo"),
        ("fr", "ma fille"),
        ("pt", "minha mãe"),
    ],
)
def test_a_relation_alone_is_not_a_name(code: str, said: str) -> None:
    assert only_a_relation(said, code)


@pytest.mark.parametrize("name", ["Sita Desai", "सीता देसाई", "Nana Patekar", "Maria"])
def test_a_real_name_is_a_name(name: str) -> None:
    assert not only_a_relation(name, "hi")
    assert not only_a_relation(name, "en")


def test_hindi_english_words_count_on_a_hindi_call() -> None:
    # Callers mix English in: "for my wife" on a Hindi call.
    assert for_someone_else("appointment for my wife please", "hi")
    # "bhai" as a way of addressing someone is not a brother.
    assert not for_someone_else("bhai, kal ka appointment milega?", "hi-Latn")


@pytest.mark.parametrize("code", CODES)
def test_every_pack_says_the_name_in_the_offer_and_the_booking(code: str) -> None:
    offer = spoken(code, "book_offer_for", time="T1", provider="P1", name="Sita")
    booked = spoken(code, "booked_for", time="T1", reference="A-7", name="Sita")
    assert "Sita" in offer and "T1" in offer and "P1" in offer
    assert "Sita" in booked and "A-7" in booked
    assert pack(code).someone_else


async def test_two_brothers_go_on_to_the_second_instead_of_anything_else() -> None:
    # 18 Nov call: after Dharmik's booking the server asked "anything else?" and the
    # caller had to remind it of Dhruvin.
    current = state("hi", "मेरे 2 भाई हैं, धार्मिक के लिए और ध्रुविन के लिए")
    current.active_flow_state.offered_slots = [
        {"provider_id": str(RAO), "starts_at": START.isoformat()},
        {"provider_id": str(RAO), "starts_at": (START + timedelta(minutes=30)).isoformat()},
    ]
    made = flow(booked_for=(None, "धार्मिक देसाई"))
    await propose(made, current, patient_name="धार्मिक देसाई", still_to_book=["ध्रुविन"])
    direct = await made.before_turn(session(), current, "हाँ", True)
    assert direct is not None
    assert "धार्मिक देसाई" in direct.response and "A-7" in direct.response
    assert "मदद" not in direct.response  # not "anything else?"
    assert "अब ध्रुविन के लिए" in direct.response and "Dr. Rao" in direct.response
    # Ready for Dhruvin: his name, the same doctor, and the booked time no longer offered.
    assert current.booking_for == "ध्रुविन" and current.still_to_book == []
    assert current.chosen_doctor == str(RAO) and current.doctor_settled
    assert [slot["starts_at"] for slot in current.active_flow_state.offered_slots] == [
        (START + timedelta(minutes=30)).isoformat()
    ]


async def test_the_last_one_in_the_group_ends_with_anything_else() -> None:
    current = state("en", "Book my brothers Dharmik and Dhruvin")
    current.booking_for, current.still_to_book = "Dhruvin", []
    made = flow(booked_for=(None, "Dhruvin"))
    await propose(made, current, patient_name="Dhruvin", still_to_book=["Dhruvin"])
    direct = await made.before_turn(session(), current, "yes", True)
    # The name being booked is never "still to book".
    assert direct is not None and direct.response.endswith("Anything else I can help with?")
    assert current.booking_for is None and current.chosen_doctor is None


async def test_me_and_my_wife_comes_back_to_the_caller() -> None:
    current = state("en", "Me and my wife Asha please")
    current.caller_name = "Nimit"
    made = flow(booked_for=(None, "Asha"))
    await propose(made, current, patient_name="Asha", still_to_book=["me"])
    direct = await made.before_turn(session(), current, "yes", True)
    assert direct is not None and "Now for Nimit:" in direct.response
    # The caller's own booking: no family member named "me".
    assert current.booking_for is None
    # Their own kind of visit is asked, then the booking is theirs.
    asked = await propose(made, current, still_to_book=[])
    assert asked["status"] == "ask_visit_type"
    result = await propose(made, current, visit_type="follow_up")
    assert result["say"].endswith("Shall I book it for you?")


@pytest.mark.parametrize("code", CODES)
def test_every_pack_can_go_on_to_the_next_person(code: str) -> None:
    for key in ("booked_short", "booked_for_short"):
        line = spoken(code, key, time="T1", reference="A-7", name="Sita")
        assert "A-7" in line and "T1" in line
    following = spoken(code, "next_booking", next="Dhruvin", provider="P1")
    assert "Dhruvin" in following and "P1" in following
    assert spoken(code, "you_for")
