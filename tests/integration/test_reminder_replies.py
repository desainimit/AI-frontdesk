"""Replies to a reminder: "1" confirms the appointment, "2" cancels it, answered by the
server from the number the reminder went to; anything else is left to the receptionist."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.appointments.commands import BookAppointment
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.models import Conversation
from app.messaging.replies import answer_reminder_reply, reply_choice
from app.notifications.models import OutboundMessage
from tests.evals.harness import EvalClinic
from tests.integration.clinic import PATIENT_NUMBER
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def test_only_a_bare_answer_is_read_as_one() -> None:
    assert reply_choice("1") == "confirm" and reply_choice("हाँ जी") == "confirm"
    assert reply_choice("2") == "cancel" and reply_choice("cancel please") == "cancel"
    assert reply_choice("1 more question about parking") is None
    assert reply_choice("can I move it to Friday?") is None
    assert reply_choice("no") is None


async def test_a_reminder_reply_confirms_or_cancels(tenancy: TenancyFixture) -> None:
    clinic = await EvalClinic(tenancy).open()
    tenant = clinic.tenant_id
    starts = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(
        hour=11, minute=0, second=0, microsecond=0
    )
    booked = await AppointmentService(UnitOfWork(clinic.sessions)).book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=starts
        ),
        f"reply-{uuid4().hex}",
    )
    conversation_id = uuid4()
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant,
                channel="sms",
                contact=PATIENT_NUMBER,
                clinic_number=clinic.number,
                patient_id=clinic.patient_id,
            )
        )
        session.add(
            OutboundMessage(
                tenant_id=tenant,
                channel="sms",
                kind="reminder",
                recipient=PATIENT_NUMBER,
                body="Reminder. Reply 1 to confirm or 2 to cancel.",
                status="sent",
                sent_at=datetime.now(UTC) - timedelta(hours=2),
                appointment_id=booked.id,
                dedupe_key=f"test:{uuid4()}",
            )
        )

    async def answer(text: str, contact: str = PATIENT_NUMBER) -> str | None:
        return await answer_reminder_reply(
            clinic.sessions, tenant, conversation_id, contact, text, "en"
        )

    # Not a reminder answer, or not the number it went to: left to the receptionist.
    assert await answer("Is there parking?") is None
    assert await answer("1", "+919800000001") is None
    confirmed = await answer("1")
    assert confirmed is not None and confirmed.startswith("Thank you")
    cancelled = await answer("2")
    assert cancelled is not None and "cancelled" in cancelled
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        row = await session.get(Appointment, booked.id)
    assert row is not None and row.status == "cancelled" and row.confirmed_at is not None
    # Nothing left to answer about.
    assert await answer("2") is None
