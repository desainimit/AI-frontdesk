"""Merging duplicate patients: two records for one person are found, and merging moves
everything to the one kept. The duplicate stays on file but leaves the list, and their
number again points at one patient."""

from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.appointments.commands import BookAppointment
from app.appointments.service import AppointmentService
from app.clinic.schemas import ScheduleWindow, WeeklySchedule
from app.clinic.service import ClinicService
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ConflictError, ValidationFailedError
from app.patients.models import Patient
from app.patients.schemas import CreatePatient, MergePatients
from app.patients.service import OverlappingVisitsError, PatientService
from app.providers.schemas import CreateProvider
from app.providers.service import ProviderService
from tests.integration.clinic import PATIENT_NUMBER, Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def at(days: int, hour: int) -> datetime:
    return (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def test_two_records_of_one_person_are_found_and_merged(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    patients = PatientService(uow)
    # Added again by hand, with her date of birth: "Meera" on the same number.
    again = await patients.create(
        clinic.owner,
        CreatePatient(display_name="Meera", phone=PATIENT_NUMBER, date_of_birth=date(1961, 8, 15)),
    )
    # Someone else on the same number (a husband) is not her duplicate.
    await patients.create(
        clinic.owner, CreatePatient(display_name="Rohan Shah", phone=PATIENT_NUMBER)
    )
    appointments = AppointmentService(uow)
    visit = await appointments.book(
        clinic.owner,
        BookAppointment(provider_id=clinic.provider_id, patient_id=again.id, starts_at=at(3, 10)),
        f"merge-{uuid4().hex}",
    )

    [pair] = await patients.duplicates(clinic.owner)
    assert pair.reason == "same_phone"
    assert {row.id for row in pair.patients} == {clinic.patient_id, again.id}

    with pytest.raises(ValidationFailedError):
        await patients.merge(clinic.owner, again.id, MergePatients(duplicate_id=again.id))
    kept = await patients.merge(
        clinic.owner, clinic.patient_id, MergePatients(duplicate_id=again.id)
    )
    assert kept.id == clinic.patient_id and kept.display_name == "Meera Shah"
    moved = await appointments.get(clinic.owner, visit.id)
    assert moved.patient_id == clinic.patient_id
    rows = {row.id: row for row in await clinic.rows(Patient)}
    assert rows[clinic.patient_id].date_of_birth == date(1961, 8, 15)
    assert rows[again.id].merged_into_id == clinic.patient_id
    # Out of the list, and not found as a duplicate again; cannot be merged twice.
    listed = {row.id for row in await patients.list(clinic.owner, 50, 0)}
    assert again.id not in listed and clinic.patient_id in listed
    assert await patients.duplicates(clinic.owner) == []
    with pytest.raises(ConflictError):
        await patients.merge(clinic.owner, clinic.patient_id, MergePatients(duplicate_id=again.id))


async def test_two_visits_at_once_are_not_merged_silently(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    patients = PatientService(uow)
    again = await patients.create(
        clinic.owner, CreatePatient(display_name="Meera Shah", phone="+919800000002")
    )
    # A second doctor, so both of them can have a visit at ten.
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
    appointments = AppointmentService(uow)
    for provider, patient in ((clinic.provider_id, clinic.patient_id), (shah.id, again.id)):
        await appointments.book(
            clinic.owner,
            BookAppointment(provider_id=provider, patient_id=patient, starts_at=at(3, 10)),
            f"merge-{uuid4().hex}",
        )
    with pytest.raises(OverlappingVisitsError):
        await patients.merge(clinic.owner, clinic.patient_id, MergePatients(duplicate_id=again.id))
    # Nothing was moved.
    rows = {row.id: row for row in await clinic.rows(Patient)}
    assert rows[again.id].merged_into_id is None
