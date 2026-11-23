"""Recall: a visit marked seen whose type asks patients back queues a "time for your next
visit" text that many days later. Taking the mark back drops it; so does booking again."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import update

from app.appointments.commands import BookAppointment, RecordVisit
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.clinic.schemas import ServiceCommand
from app.clinic.service import ClinicService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.notifications.models import OutboundMessage
from tests.integration.clinic import Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def at(days: int, hour: int) -> datetime:
    return (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def recalls(clinic: Clinic) -> list[OutboundMessage]:
    return [row for row in await clinic.rows(OutboundMessage) if row.kind == "recall"]


async def test_a_seen_visit_asks_the_patient_back(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    checkup = await ClinicService(uow).save_service(
        clinic.owner,
        ServiceCommand(name="Check-up", duration_minutes=30, recall_after_days=180),
    )
    assert checkup.recall_after_days == 180
    service = AppointmentService(uow)
    booked = await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id,
            patient_id=clinic.patient_id,
            service_id=checkup.id,
            starts_at=at(3, 10),
        ),
        f"recall-{uuid4().hex}",
    )
    now = datetime.now(UTC)
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, clinic.owner.tenant_id)
        await session.execute(
            update(Appointment)
            .where(Appointment.id == booked.id)
            .values(starts_at=now - timedelta(minutes=40), ends_at=now - timedelta(minutes=10))
        )

    await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="completed", expected_version=1)
    )
    [recall] = await recalls(clinic)
    assert recall.status == "queued"
    assert timedelta(days=179) < recall.available_at - now < timedelta(days=181)
    assert "Meera" in recall.body and "next visit" in recall.body

    # The mark taken back: the recall goes with it.
    await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="booked", expected_version=2)
    )
    assert [row.status for row in await recalls(clinic)] == ["cancelled"]

    # Seen again, then they book their next visit before the text is due: it is dropped.
    await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="completed", expected_version=3)
    )
    assert sorted(row.status for row in await recalls(clinic)) == ["cancelled", "queued"]
    await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=at(5, 11)
        ),
        f"recall-{uuid4().hex}",
    )
    assert [row.status for row in await recalls(clinic)] == ["cancelled", "cancelled"]
