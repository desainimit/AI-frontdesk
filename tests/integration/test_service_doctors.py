"""An appointment type only some doctors do: booking or looking for it with anyone else
is refused, "who is free?" leaves the others out, and only this clinic's doctors can be
chosen."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.appointments.availability import AvailabilityService
from app.appointments.commands import BookAppointment, SlotQuery
from app.appointments.errors import NotThisDoctorError
from app.appointments.service import AppointmentService
from app.clinic.schemas import ScheduleWindow, ServiceCommand, WeeklySchedule
from app.clinic.service import ClinicService
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ValidationFailedError
from app.providers.schemas import CreateProvider
from app.providers.service import ProviderService
from tests.integration.clinic import Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def at(days: int, hour: int) -> datetime:
    return (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def test_a_type_only_some_doctors_do(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    [rao] = await ProviderService(uow).list(clinic.owner, 10, 0)
    shah = await ProviderService(uow).create(
        clinic.owner, CreateProvider(location_id=rao.location_id, display_name="Dr. Shah")
    )
    await ClinicService(uow).set_schedule(
        clinic.owner,
        shah.id,
        WeeklySchedule(
            windows=[
                ScheduleWindow(weekday=day, starts="08:00", ends="20:00")  # pyright: ignore[reportArgumentType]
                for day in range(7)
            ]
        ),
    )
    clinics = ClinicService(uow)
    with pytest.raises(ValidationFailedError):
        await clinics.save_service(
            clinic.owner,
            ServiceCommand(name="Scan", duration_minutes=30, provider_ids=[uuid4()]),
        )
    scan = await clinics.save_service(
        clinic.owner,
        ServiceCommand(name="Scan", duration_minutes=30, provider_ids=[shah.id, shah.id]),
    )
    assert scan.provider_ids == [shah.id]

    appointments = AppointmentService(uow)
    with pytest.raises(NotThisDoctorError):
        await appointments.book(
            clinic.owner,
            BookAppointment(
                provider_id=clinic.provider_id,
                patient_id=clinic.patient_id,
                service_id=scan.id,
                starts_at=at(3, 10),
            ),
            f"doctors-{uuid4().hex}",
        )
    booked = await appointments.book(
        clinic.owner,
        BookAppointment(
            provider_id=shah.id,
            patient_id=clinic.patient_id,
            service_id=scan.id,
            starts_at=at(3, 10),
        ),
        f"doctors-{uuid4().hex}",
    )
    assert booked.provider_id == shah.id

    query = SlotQuery(starts_at=at(4, 0), ends_at=at(5, 0))
    free = await AvailabilityService(uow).slots_for_each(
        clinic.owner, [clinic.provider_id, shah.id], query, scan.id
    )
    assert list(free) == [shah.id] and free[shah.id]
    # Any doctor does a type without a list.
    plain = await clinics.save_service(
        clinic.owner, ServiceCommand(name="Check-up", duration_minutes=30)
    )
    free = await AvailabilityService(uow).slots_for_each(
        clinic.owner, [clinic.provider_id, shah.id], query, plain.id
    )
    assert set(free) == {clinic.provider_id, shah.id}
