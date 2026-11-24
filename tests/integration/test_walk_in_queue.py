"""Today's waiting room: patients marked arrived wait in order of their time; a doctor
whose earliest waiting patient's time has passed is running late by that much; a
walk-in gets the doctor's next free time today and is marked arrived at once."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from app.appointments.commands import BookAppointment, RecordVisit, WalkIn
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.auth.context import ActorType
from app.clinic.schemas import ScheduleWindow, WeeklySchedule
from app.clinic.service import ClinicService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import AuthorizationError
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from tests.integration.clinic import Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


async def test_the_waiting_room_and_a_walk_in(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    # Open all day, so a free time today exists whenever this runs.
    await ClinicService(uow).set_schedule(
        clinic.owner,
        clinic.provider_id,
        WeeklySchedule(
            windows=[
                ScheduleWindow(weekday=day, starts="00:00", ends="23:59")  # pyright: ignore[reportArgumentType]
                for day in range(7)
            ]
        ),
    )
    local = datetime.now(ZoneInfo("Asia/Kolkata"))
    if local.hour == 23 and local.minute >= 15:
        pytest.skip("Too close to midnight for a free time today.")
    service = AppointmentService(uow)
    soon = (datetime.now(UTC) + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    booked = await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=soon
        ),
        f"queue-{uuid4().hex}",
    )
    # Their time was twenty-five minutes ago (moved back the only way it can be).
    now = datetime.now(UTC)
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, clinic.owner.tenant_id)
        await session.execute(
            update(Appointment)
            .where(Appointment.id == booked.id)
            .values(starts_at=now - timedelta(minutes=25), ends_at=now + timedelta(minutes=5))
        )
    await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="arrived", expected_version=1)
    )

    [room] = await service.queue(clinic.owner)
    assert room.provider_name == "Dr. Rao"
    assert [row.appointment_id for row in room.waiting] == [booked.id]
    assert room.waiting[0].patient_name == "Meera Shah"
    assert 24 <= room.running_late_minutes <= 26

    walker = await PatientService(uow).create(
        clinic.owner, CreatePatient(display_name="Ravi Iyer", phone="+919800000003")
    )
    walked = await service.walk_in(
        clinic.owner, WalkIn(patient_id=walker.id, provider_id=clinic.provider_id)
    )
    assert walked.arrived_at is not None and walked.status == "booked"
    assert walked.starts_at.date() <= (datetime.now(UTC) + timedelta(days=1)).date()
    [room] = await service.queue(clinic.owner)
    assert [row.appointment_id for row in room.waiting] == [booked.id, walked.id]

    # Walk-ins are for the front desk.
    caller = replace(
        clinic.owner,
        actor_type=ActorType.CALLER,
        actor_id=None,
        patient_id=walker.id,
        conversation_id=uuid4(),
    )
    with pytest.raises(AuthorizationError):
        await service.walk_in(caller, WalkIn(patient_id=walker.id, provider_id=clinic.provider_id))
