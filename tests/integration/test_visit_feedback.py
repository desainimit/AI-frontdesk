"""After-visit feedback: a visit marked seen at a clinic that asks queues "how was it?";
a 4 or 5 is thanked with the review link, a 1 to 3 opens a ticket for the team, and a
bare "1" after a newer reminder still confirms the reminder instead."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import update

from app.appointments.commands import BookAppointment, RecordVisit
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.models import Conversation
from app.messaging.replies import answer_feedback_reply
from app.notifications.models import OutboundMessage
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from app.tickets.models import Ticket
from tests.integration.clinic import PATIENT_NUMBER, Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy

OTHER = "+919800000005"


async def seen(clinic: Clinic, patient_id: object, hours_ago: int) -> Appointment:
    service = AppointmentService(UnitOfWork(clinic.sessions))
    soon = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(
        hour=9 + hours_ago, minute=0, second=0, microsecond=0
    )
    booked = await service.book(
        clinic.owner,
        BookAppointment(provider_id=clinic.provider_id, patient_id=patient_id, starts_at=soon),  # pyright: ignore[reportArgumentType]
        f"feedback-{uuid4().hex}",
    )
    start = datetime.now(UTC) - timedelta(hours=hours_ago)
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        await session.execute(
            update(Appointment)
            .where(Appointment.id == booked.id)
            .values(starts_at=start, ends_at=start + timedelta(minutes=30))
        )
    await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="completed", expected_version=1)
    )
    return booked  # pyright: ignore[reportReturnType]


async def test_ratings_after_a_visit(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    settings = SettingsService(clinic.sessions)
    section = (await settings.get(clinic.owner)).settings.notifications.model_dump(mode="json")
    section.update(
        feedback_enabled=True, review_link="https://g.page/r/sunrise-review", feedback_hours_after=2
    )
    await settings.save(clinic.owner, SettingsSection.NOTIFICATIONS, section)
    other = await PatientService(UnitOfWork(clinic.sessions)).create(
        clinic.owner, CreatePatient(display_name="Ravi Iyer", phone=OTHER)
    )
    happy = await seen(clinic, clinic.patient_id, 3)
    unhappy = await seen(clinic, other.id, 4)

    queued = [row for row in await clinic.rows(OutboundMessage) if row.kind == "feedback"]
    assert {row.recipient for row in queued} == {PATIENT_NUMBER, OTHER}
    assert all(row.status == "queued" for row in queued)
    # Sent: as the worker would, once its time came.
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        await session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.kind == "feedback")
            .values(status="sent", sent_at=datetime.now(UTC) - timedelta(minutes=5))
        )
        for number in (PATIENT_NUMBER, OTHER):
            session.add(
                Conversation(
                    id=uuid4(),
                    tenant_id=clinic.tenant_id,
                    channel="sms",
                    contact=number,
                    clinic_number=clinic.number,
                )
            )

    async def reply(text: str, contact: str) -> str | None:
        return await answer_feedback_reply(
            clinic.sessions, clinic.tenant_id, uuid4(), contact, text, "en"
        )

    assert await reply("Was it Dr. Rao I saw?", PATIENT_NUMBER) is None
    thanked = await reply("5", PATIENT_NUMBER)
    assert thanked is not None and "https://g.page/r/sunrise-review" in thanked
    sorry = await reply("2", OTHER)
    assert sorry is not None and "get in touch" in sorry
    rows = {row.id: row for row in await clinic.rows(Appointment)}
    assert rows[happy.id].feedback_score == 5 and rows[unhappy.id].feedback_score == 2
    [ticket] = [row for row in await clinic.rows(Ticket) if row.category == "feedback"]
    assert ticket.appointment_id == unhappy.id
    # Answered once: a second number is left to the receptionist.
    assert await reply("4", PATIENT_NUMBER) is None

    # A reminder sent after the feedback text: a "1" is the reminder's answer.
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        session.add(
            OutboundMessage(
                tenant_id=clinic.tenant_id,
                channel="sms",
                kind="reminder",
                recipient=OTHER,
                body="Reminder. Reply 1 to confirm or 2 to cancel.",
                status="sent",
                sent_at=datetime.now(UTC),
                appointment_id=unhappy.id,
                dedupe_key=f"test:{uuid4()}",
            )
        )
    assert await reply("1", OTHER) is None
