"""The receptionist by text, the staff who take a thread over, tickets and the test chat."""

from collections.abc import Callable
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.ai.llm.base import ChatRequest, LLMUnavailableError, ToolCall, ToolResult
from app.ai.models import AiTurn
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.clinic.schemas import ServiceCommand
from app.clinic.service import ClinicService
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.service import ConversationService, InboundTexts, StaffText, TextAssistant
from app.messaging.test_chat import TestChat
from app.notifications.models import OutboundMessage
from app.patients.models import Patient
from app.patients.service import PatientService
from app.settings.industries import BusinessType
from app.settings.models import TenantSettings
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from app.tickets.service import NewTicket, TicketService, TicketText, UpdateTicket
from tests.fake_llm import Step
from tests.integration.clinic import PATIENT_NUMBER, Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def book_first_offered(request: ChatRequest) -> list[ToolCall]:
    offered = request.turns[-1]
    assert isinstance(offered, ToolResult) and offered.content["status"] == "available"
    slot = offered.content["items"][0]
    return [
        ToolCall(
            "c2",
            "book_appointment",
            {"provider_id": slot["provider_id"], "starts_at": slot["starts_at"]},
        )
    ]


@pytest.mark.parametrize("answer,books", [("હા", True), ("ના", False), ("હા પણ કાલે", False)])
async def test_gujarati_booking_requires_current_explicit_confirmation(
    tenancy: TenancyFixture, answer: str, books: bool
) -> None:
    clinic = await Clinic(tenancy).open()
    settings = SettingsService(clinic.sessions, tenancy.settings)
    before = (await settings.get(clinic.owner)).settings
    await settings.save(
        clinic.owner,
        SettingsSection.CALLS,
        {
            **before.calls.model_dump(mode="json"),
            "enabled": False,
        },
    )
    await settings.save(
        clinic.owner,
        SettingsSection.RECEPTIONIST,
        {
            **before.receptionist.model_dump(mode="json"),
            "languages": {
                "default_language": "en",
                "enabled_languages": ["en", "gu"],
                "auto_detect": True,
            },
        },
    )
    runtime, model = clinic.runtime(
        clinic.availability(), book_first_offered, "કૃપા કરીને નવો સમય જણાવો."
    )
    assistant = TextAssistant(runtime)
    thread = await clinic.text("મારે ડૉક્ટરની મુલાકાત બુક કરાવવી છે")
    await assistant.answer(clinic.tenant_id, thread)
    proposal = (await clinic.rows(OutboundMessage))[-1].body
    assert "Dr. Rao" in proposal and "બુક કરી દઉં?" in proposal
    assert "Dr. Rao" in proposal and "AM" not in proposal and "PM" not in proposal
    assert await clinic.rows(Appointment) == []
    await clinic.text(answer)
    await assistant.answer(clinic.tenant_id, thread)
    appointments = await clinic.rows(Appointment)
    assert len(appointments) == int(books)
    if books:
        assert appointments[0].patient_id == clinic.patient_id
        replies = [row.body for row in await clinic.rows(OutboundMessage) if row.kind == "reply"]
        assert any("બુક થઈ ગઈ છે" in body for body in replies)
        assert len(model.requests) == 2
    else:
        assert not any("બુક થઈ ગઈ છે" in row.body for row in await clinic.rows(OutboundMessage))
    other = ConversationService(clinic.sessions)
    assert await other.list(tenancy.context(tenancy.b), 10, 0) == []


async def test_nail_salon_text_booking_uses_the_configured_service(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    async with tenancy.admin.begin() as db:
        config = (
            await db.scalars(
                select(TenantSettings).where(TenantSettings.tenant_id == clinic.tenant_id)
            )
        ).one()
        config.document = {**config.document, "business_type": BusinessType.NAIL_SALON}
    service = await ClinicService(UnitOfWork(clinic.sessions)).save_service(
        clinic.owner,
        ServiceCommand(
            name="Gel manicure with nail art",
            category="Nail art",
            duration_minutes=35,
            buffer_minutes=10,
            price_display="INR 800-1200",
            provider_ids=[clinic.provider_id],
        ),
    )
    check = clinic.availability()[0]
    assert check.arguments is not None
    arguments = {key: value for key, value in check.arguments.items() if key != "visit_type"}

    def select_service(request: ChatRequest) -> Step:
        result = request.turns[-1]
        assert isinstance(result, ToolResult) and result.content["status"] == "service_required"
        return [ToolCall("c2", "check_availability", {**arguments, "service_id": str(service.id)})]

    def propose(request: ChatRequest) -> Step:
        call = book_first_offered(request)[0]
        assert call.arguments is not None
        return [ToolCall("c3", call.name, {**call.arguments, "service_id": str(service.id)})]

    runtime, model = clinic.runtime(
        [ToolCall("c1", "check_availability", arguments)], select_service, propose
    )
    assistant = TextAssistant(runtime)
    thread = await clinic.text("Please book a gel manicure with nail art in three days.")
    await assistant.answer(clinic.tenant_id, thread)
    assert "Nail Salon" in model.requests[0].system
    assert "INR 800-1200" in model.requests[0].system
    assert await clinic.rows(Appointment) == []
    await clinic.text("YES")
    await assistant.answer(clinic.tenant_id, thread)
    booked = (await clinic.rows(Appointment))[0]
    assert booked.service_id == service.id
    assert booked.visit_type is None
    assert (booked.ends_at - booked.starts_at).total_seconds() == 45 * 60


@pytest.mark.parametrize("business_type", [BusinessType.CLINIC, BusinessType.MED_SPA])
async def test_a_patient_books_by_text_and_staff_take_the_thread_over(
    tenancy: TenancyFixture,
    business_type: BusinessType,
) -> None:
    clinic = await Clinic(tenancy).open()
    if business_type == BusinessType.MED_SPA:
        async with tenancy.admin.begin() as session:
            config = (
                await session.scalars(
                    select(TenantSettings).where(TenantSettings.tenant_id == clinic.tenant_id)
                )
            ).one()
            config.document = {**config.document, "business_type": business_type.value}
    runtime, model = clinic.runtime(clinic.availability(), book_first_offered)
    assistant = TextAssistant(runtime)

    # A known number is that patient; the model only proposes, the server asks.
    thread = await clinic.text("Please book me in with Dr Rao in three days.")
    assert await assistant.answer(clinic.tenant_id, thread) is False
    assert ("assess eligibility" in model.requests[0].system) == (
        business_type == BusinessType.MED_SPA
    )
    asked = (await clinic.rows(OutboundMessage))[-1]
    assert (asked.kind, asked.recipient, asked.sender) == ("reply", PATIENT_NUMBER, clinic.number)
    assert "Dr. Rao" in asked.body and "Shall I book it" in asked.body
    # Times are worded for people, never as raw timestamps.
    assert "T0" not in asked.body and "+05:30" not in asked.body
    assert await clinic.rows(Appointment) == []

    # A plain yes is answered by the server itself: the model is not asked again.
    await clinic.text("YES")
    await assistant.answer(clinic.tenant_id, thread)
    assert len(model.requests) == 2
    booked = await clinic.rows(Appointment)
    assert [(row.patient_id, row.provider_id, row.status) for row in booked] == [
        (clinic.patient_id, clinic.provider_id, "booked")
    ]
    # The confirmation text goes out as the clinic's template words it.
    assert any("you're booked" in row.body for row in await clinic.rows(OutboundMessage))
    turns = await clinic.rows(AiTurn)
    assert [(row.channel, row.outcome) for row in turns] == [
        ("sms", "confirmation"),
        ("sms", "confirmation"),
    ]
    assert turns[0].tools == ["check_availability", "book_appointment"]

    # Staff see the thread, write in it (which takes it over) and hand it back.
    threads = ConversationService(clinic.sessions)
    listed = await threads.list(clinic.owner, 10, 0)
    assert [(row.patient_name, row.handler, row.unread) for row in listed] == [
        ("Meera Shah", "assistant", 2)
    ]
    detail = await threads.reply(clinic.owner, thread, StaffText(body="See you then, Meera."))
    assert [message.author for message in detail.messages] == [
        "patient",
        "assistant",
        "patient",
        "assistant",
        "staff",
    ]
    assert (detail.handler, detail.unread, detail.messages[-1].delivery) == ("staff", 0, "queued")
    # While staff hold the thread the receptionist stays out of it.
    received = await InboundTexts(clinic.sessions).receive(
        clinic.tenant_id, clinic.number, PATIENT_NUMBER, "Thanks!", "SM" + uuid4().hex
    )
    assert received.answer is False
    assert (await threads.hand_back(clinic.owner, thread)).handler == "assistant"
    # The other clinic sees none of it.
    assert await threads.list(tenancy.context(tenancy.b), 10, 0) == []


async def test_a_question_about_a_day_is_answered_and_books_nothing(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    runtime, model = clinic.runtime(
        clinic.availability(), book_first_offered, "Dr. Rao is free that day. Which time suits you?"
    )
    thread = await clinic.text("Can I see Dr Rao in three days?")
    await TextAssistant(runtime).answer(clinic.tenant_id, thread)

    refused = model.requests[-1].turns[-1]
    assert isinstance(refused, ToolResult) and refused.content["status"] == "no_time_chosen"
    assert (await clinic.rows(OutboundMessage))[-1].body.endswith("Which time suits you?")
    assert await clinic.rows(Appointment) == []
    assert (await ConversationService(clinic.sessions).get(clinic.owner, thread)).handler == (
        "assistant"
    )


async def test_when_a_turn_breaks_the_patient_is_told_and_a_ticket_waits(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    runtime, _ = clinic.runtime(RuntimeError("broken"))
    thread = await clinic.text("Do you do blood tests?")
    await TextAssistant(runtime).answer(clinic.tenant_id, thread)

    assert "passed it to the team" in (await clinic.rows(OutboundMessage))[-1].body
    assert (await ConversationService(clinic.sessions).get(clinic.owner, thread)).handler == "staff"
    waiting = await TicketService(clinic.sessions).list(clinic.owner, 10, 0)
    assert [(row.conversation_id, row.priority) for row in waiting] == [(thread, "high")]


async def test_when_the_model_is_down_the_patient_is_told_and_a_ticket_waits(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    down = LLMUnavailableError("down")
    runtime, _ = clinic.runtime(down, down, down)
    thread = await clinic.text("Do you do blood tests?")
    await TextAssistant(runtime).answer(clinic.tenant_id, thread)

    sent = (await clinic.rows(OutboundMessage))[-1]
    assert "passed it to the team" in sent.body
    threads, tickets = ConversationService(clinic.sessions), TicketService(clinic.sessions)
    assert (await threads.get(clinic.owner, thread)).handler == "staff"
    waiting = await tickets.list(clinic.owner, 10, 0)
    assert [
        (row.source, row.conversation_id, row.patient_name, row.priority) for row in waiting
    ] == [("sms", thread, "Meera Shah", "high")]
    assert (await clinic.rows(AiTurn))[-1].outcome == "unavailable"

    # Staff work the ticket: a note for colleagues, a reply to the patient, then done.
    ticket = waiting[0]
    await tickets.note(clinic.owner, ticket.id, TicketText(body="Lab is open on weekdays."))
    await tickets.reply(clinic.owner, ticket.id, TicketText(body="Yes, weekdays 8 to 11."))
    reply = (await clinic.rows(OutboundMessage))[-1]
    assert (reply.kind, reply.channel, reply.recipient) == ("ticket_reply", "sms", PATIENT_NUMBER)
    detail = await tickets.update(
        clinic.owner, ticket.id, UpdateTicket(status="resolved", assignee_id=tenancy.a.user_id)
    )
    kinds = [event.kind for event in detail.events]
    assert kinds[:3] == ["created", "note", "reply"]
    assert sorted(kinds[3:]) == ["assignment", "status"]
    assert detail.reply_by == "sms" and detail.assignee_name == "Admin A"
    assert (await tickets.counts(clinic.owner)).open == 0
    # A ticket opened by hand gets the next number.
    manual = await tickets.create(clinic.owner, NewTicket(subject="Call the lab"))
    assert (manual.number, manual.source) == (ticket.number + 1, "manual")


async def test_the_test_chat_looks_things_up_but_changes_nothing(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    runtime, _ = clinic.runtime(clinic.availability(), book_first_offered)
    chat = TestChat(runtime)
    prepared = await chat.prepare(clinic.owner, None)
    events = [event async for event in chat.run(prepared, "Book me with Dr Rao in three days")]
    names = [name for name, _ in events]
    assert names[0] == "start" and names[-1] == "done"
    assert ("working", {"label": "Checked free times"}) in events
    said = " ".join(data["text"] for name, data in events if name == "say")
    assert "test chat" in said
    assert await clinic.rows(Appointment) == [] and await clinic.rows(OutboundMessage) == []
    # The same chat goes on where it stopped.
    again = await chat.prepare(clinic.owner, prepared.session.conversation_id)
    assert again.session.conversation_id == prepared.session.conversation_id
    assert len(again.state.transcript_turns) == 2


def book_first_offered_for(name: str) -> Callable[[ChatRequest], Step]:
    def step(request: ChatRequest) -> Step:
        offered = request.turns[-1]
        assert isinstance(offered, ToolResult) and offered.content["status"] == "available"
        slot = offered.content["items"][0]
        return [
            ToolCall(
                "c2",
                "book_appointment",
                {
                    "provider_id": slot["provider_id"],
                    "starts_at": slot["starts_at"],
                    "patient_name": name,
                },
            )
        ]

    return step


async def test_a_caller_books_for_their_mother_in_her_name(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    runtime, _ = clinic.runtime(clinic.availability(), book_first_offered_for("Sita Desai"))
    assistant = TextAssistant(runtime)
    thread = await clinic.text("Please book my mother Sita Desai in with Dr Rao.")
    await assistant.answer(clinic.tenant_id, thread)
    asked = (await clinic.rows(OutboundMessage))[-1].body
    assert "for Sita Desai" in asked
    # Nobody is added before the yes.
    assert len(await clinic.rows(Patient)) == 1

    await clinic.text("YES")
    await assistant.answer(clinic.tenant_id, thread)
    patients = {row.id: row for row in await clinic.rows(Patient)}
    [booked] = await clinic.rows(Appointment)
    mother = patients[booked.patient_id]
    assert mother.display_name == "Sita Desai" and mother.id != clinic.patient_id
    # Reached through the caller's phone, and never taken for the caller.
    assert (mother.phone, mother.contact_patient_id) == (PATIENT_NUMBER, clinic.patient_id)
    callers = [row for row in patients.values() if row.contact_patient_id is None]
    assert [row.id for row in callers] == [clinic.patient_id]
    # Staff see who booked her in, on the appointment and on her record.
    [listed] = await AppointmentService(UnitOfWork(clinic.sessions)).list(clinic.owner, 10, 0)
    assert (listed.patient_name, listed.booked_by_name) == ("Sita Desai", "Meera Shah")
    record = await PatientService(UnitOfWork(clinic.sessions)).get(clinic.owner, mother.id)
    assert (record.contact_patient_id, record.contact_name) == (clinic.patient_id, "Meera Shah")
    own = await PatientService(UnitOfWork(clinic.sessions)).get(clinic.owner, clinic.patient_id)
    assert own.contact_name is None


@pytest.mark.parametrize("answer", ["yes", "ok"])
async def test_pending_booking_precedes_a_sent_reminder(
    tenancy: TenancyFixture, answer: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.appointments.commands import BookAppointment
    from app.core.database.rls import set_tenant_scope
    from tests.integration.test_appointment_series import at

    clinic = await Clinic(tenancy).open()
    prior = await AppointmentService(UnitOfWork(clinic.sessions)).book(
        clinic.owner,
        BookAppointment(
            patient_id=clinic.patient_id, provider_id=clinic.provider_id, starts_at=at(5, 11)
        ),
    )
    async with tenancy.admin.begin() as db:
        await set_tenant_scope(db, clinic.tenant_id)
        db.add(
            OutboundMessage(
                tenant_id=clinic.tenant_id,
                channel="sms",
                kind="reminder",
                recipient=PATIENT_NUMBER,
                body="Reply 1 to confirm",
                status="sent",
                sent_at=datetime.now(UTC) - timedelta(hours=1),
                appointment_id=prior.id,
                dedupe_key=f"test:{uuid4()}",
            )
        )
    runtime, _ = clinic.runtime(clinic.availability(), book_first_offered)
    assistant = TextAssistant(runtime)
    thread = await clinic.text("Book another appointment in three days.")
    await assistant.answer(clinic.tenant_id, thread)
    assert "Shall I book" in (await clinic.rows(OutboundMessage))[-1].body
    await clinic.text(answer)
    await assistant.answer(clinic.tenant_id, thread)
    rows = await clinic.rows(Appointment)
    assert len(rows) == 2
    assert next(row for row in rows if row.id == prior.id).confirmed_at is None


@pytest.mark.parametrize("industry", list(BusinessType))
async def test_half_past_move_beats_old_reminder_and_respects_scoped_exception(
    tenancy: TenancyFixture, industry: BusinessType
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.appointments.commands import BookAppointment
    from app.core.database.rls import set_tenant_scope
    from tests.evals.scenarios import LIST_MINE
    from tests.integration.test_appointment_series import at

    clinic = await Clinic(tenancy).open()
    tenant = clinic.tenant_id
    async with tenancy.admin.begin() as db:
        await set_tenant_scope(db, tenant)
        config = (
            await db.scalars(select(TenantSettings).where(TenantSettings.tenant_id == tenant))
        ).one()
        config.document = {**config.document, "business_type": industry}
    uow = UnitOfWork(clinic.sessions)
    service = await ClinicService(uow).save_service(
        clinic.owner, ServiceCommand(name="Consultation", duration_minutes=60)
    )
    settings = SettingsService(clinic.sessions)
    await settings.save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {
            "rescheduling_enabled": False,
            "cancellation_notice_minutes": 43200,
            "overrides": [
                {
                    "scope": "service",
                    "target_id": str(service.id),
                    "rescheduling_enabled": True,
                    "cancellation_notice_minutes": 10,
                    "start_interval_minutes": 15,
                }
            ],
        },
    )
    earlier = at(5, 17)
    later = earlier + timedelta(minutes=30)
    prior = await AppointmentService(uow).book(
        clinic.owner,
        BookAppointment(
            patient_id=clinic.patient_id,
            provider_id=clinic.provider_id,
            starts_at=later,
            service_id=service.id,
        ),
    )
    async with tenancy.admin.begin() as db:
        await set_tenant_scope(db, tenant)
        db.add(
            OutboundMessage(
                tenant_id=tenant,
                channel="sms",
                kind="reminder",
                recipient=PATIENT_NUMBER,
                body="Reply 1 to confirm",
                status="sent",
                sent_at=datetime.now(UTC) - timedelta(hours=1),
                appointment_id=prior.id,
                dedupe_key=f"test:{uuid4()}",
            )
        )

    def move(start: datetime) -> list[ToolCall]:
        return [
            ToolCall(
                "c2",
                "reschedule_appointment",
                {"appointment_id": str(prior.id), "starts_at": start.isoformat()},
            )
        ]

    runtime, _ = clinic.runtime(LIST_MINE, move(earlier), LIST_MINE, move(later))
    assistant = TextAssistant(runtime)
    for target, phrase in [
        (earlier, "Move my appointment to 5:00 PM."),
        (later, "Move it back to 5:30 PM please."),
    ]:
        thread = await clinic.text(phrase)
        await assistant.answer(tenant, thread)
        assert "Is that okay?" in (await clinic.rows(OutboundMessage))[-1].body
        assert (await clinic.rows(Appointment))[0].starts_at != target
        await clinic.text("Yes")
        await assistant.answer(tenant, thread)
        rows = await clinic.rows(Appointment)
        assert len(rows) == 1 and rows[0].id == prior.id and rows[0].starts_at == target
        assert rows[0].confirmed_at is None
