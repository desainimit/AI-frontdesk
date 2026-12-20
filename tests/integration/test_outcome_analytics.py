"""The owner's outcome numbers: calls and the share that ended in a booking, time on
calls, calls passed to the team, and of visits marked, the share who came."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from sqlalchemy import select, update

from app.api.assistant import outcome_summary
from app.appointments.commands import BookAppointment, RecordVisit
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.audit.events import AuditAction
from app.audit.models import AuditEvent
from app.auth.context import ActorType
from app.calls.models import Call, PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from tests.integration.clinic import Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


async def test_the_owner_sees_booking_and_attendance_rates(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = AppointmentService(uow)
    now = datetime.now(UTC)
    # Two visits that already happened: one seen, one not come.
    other = await PatientService(uow).create(
        clinic.owner, CreatePatient(display_name="Ravi Iyer", phone="+919800000004")
    )
    marked: list[UUID] = []
    for patient, hour in ((clinic.patient_id, 10), (other.id, 11)):
        row = await service.book(
            clinic.owner,
            BookAppointment(
                provider_id=clinic.provider_id,
                patient_id=patient,
                starts_at=(now + timedelta(days=2)).replace(
                    hour=hour, minute=0, second=0, microsecond=0
                ),
            ),
            f"outcome-{uuid4().hex}",
        )
        marked.append(row.id)
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        for index, identity in enumerate(marked):
            start = now - timedelta(hours=3 + index)
            await session.execute(
                update(Appointment)
                .where(Appointment.id == identity)
                .values(starts_at=start, ends_at=start + timedelta(minutes=30))
            )
    await service.record_visit(
        clinic.owner, marked[0], RecordVisit(outcome="completed", expected_version=1)
    )
    await service.record_visit(
        clinic.owner, marked[1], RecordVisit(outcome="no_show", expected_version=1)
    )

    # Two calls of four minutes; the receptionist booked on one of them.
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        line = await session.scalar(
            select(PhoneNumber.id).where(PhoneNumber.number == clinic.number)
        )
        calls = [
            Call(
                tenant_id=clinic.tenant_id,
                phone_number_id=line,
                provider_call_id="CA" + uuid4().hex,
                status="completed",
                started_at=now - timedelta(minutes=10),
                ended_at=now - timedelta(minutes=6),
            )
            for _ in range(2)
        ]
        session.add_all(calls)
        await session.flush()
        session.add(
            AuditEvent(
                tenant_id=clinic.tenant_id,
                actor_type=ActorType.SYSTEM.value,
                action=AuditAction.APPOINTMENT_CREATED.value,
                resource_type="appointment",
                resource_id=uuid4(),
                request_id=uuid4(),
                call_id=calls[0].id,
            )
        )

        # These writes fall after the end of the UTC reporting period. Each call
        # still belongs to its own start day, and a call with two writes counts once.
        for call in calls:
            session.add(
                AuditEvent(
                    tenant_id=clinic.tenant_id,
                    actor_type=ActorType.SYSTEM.value,
                    action=AuditAction.APPOINTMENT_RESCHEDULED.value,
                    resource_type="appointment",
                    resource_id=uuid4(),
                    request_id=uuid4(),
                    call_id=call.id,
                    created_at=now + timedelta(days=1),
                )
            )

    database = SimpleNamespace(session_factory=clinic.sessions)
    today = now.date()
    summary = await outcome_summary(
        clinic.owner,
        database,  # pyright: ignore[reportArgumentType]
        today - timedelta(days=1),
        today,
    )
    assert summary.calls == 2 and summary.calls_with_booking == 1
    assert summary.booking_rate == 0.5
    assert (
        summary.class_seats,
        summary.linked_visits,
        summary.recurring_visits,
        summary.credits_used,
    ) == (0, 0, 0, 0)
    assert summary.calls_with_appointment_change == 2
    assert summary.average_call_seconds is not None and 239 <= summary.average_call_seconds <= 241
    assert summary.booked_by_receptionist == 1
    assert (summary.attended, summary.no_show, summary.attended_rate) == (1, 1, 0.5)
