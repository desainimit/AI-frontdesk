"""Repeating a visit: the front desk books the same visit every few weeks at the same
time of day. A week that is taken is left out and listed; repeats get reminders but no
confirmation of their own; cancelling the rest of a series sends one text, not many."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.appointments.commands import BookAppointment, CancelSeries, RepeatAppointment
from app.appointments.errors import AppointmentStateError
from app.appointments.service import AppointmentService
from app.core.database.unit_of_work import UnitOfWork
from app.notifications.models import OutboundMessage
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from tests.integration.clinic import Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy

ZONE = ZoneInfo("Asia/Kolkata")


def at(days: int, hour: int) -> datetime:
    return (datetime.now(ZONE) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def test_a_visit_is_repeated_weekly_and_the_rest_cancelled_at_once(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = AppointmentService(uow)
    first = await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=at(2, 10)
        ),
        f"series-{uuid4().hex}",
    )
    # Someone else already has the third week.
    other = await PatientService(uow).create(
        clinic.owner, CreatePatient(display_name="Ravi Iyer", phone="+919800000001")
    )
    await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=other.id, starts_at=at(2 + 14, 10)
        ),
        f"series-{uuid4().hex}",
    )

    result = await service.repeat(clinic.owner, first.id, RepeatAppointment(every_weeks=1, times=4))
    assert [row.starts_at for row in result.booked] == [at(9, 10), at(23, 10)]
    assert result.skipped == [at(16, 10)]
    assert {row.series_id for row in result.booked} == {first.id}
    # The same local time each week.
    assert all(row.starts_at.astimezone(ZONE).hour == 10 for row in result.booked)
    # Done again, nothing is booked twice.
    again = await service.repeat(clinic.owner, first.id, RepeatAppointment(every_weeks=1, times=4))
    assert [row.id for row in again.booked] == [row.id for row in result.booked]

    texts = [row for row in await clinic.rows(OutboundMessage) if row.recipient == "+919812345678"]
    repeats = {row.id for row in result.booked}
    assert not [
        row for row in texts if row.appointment_id in repeats and row.kind == "confirmation"
    ]
    assert [row for row in texts if row.appointment_id in repeats and row.kind == "reminder"]

    # From the second visit on: it and the later one are cancelled, with one text.
    second = result.booked[0]
    cancelled = await service.cancel_series(
        clinic.owner, second.id, CancelSeries(expected_version=second.version)
    )
    assert [row.id for row in cancelled] == [row.id for row in result.booked]
    assert all(row.status == "cancelled" for row in cancelled)
    notices = [
        row
        for row in await clinic.rows(OutboundMessage)
        if row.appointment_id in repeats and row.kind == "cancellation"
    ]
    assert len({row.appointment_id for row in notices}) == 1
    replay = await service.repeat(clinic.owner, first.id, RepeatAppointment(every_weeks=1, times=4))
    assert replay.booked == [] and replay.skipped == [at(day, 10) for day in (9, 16, 23)]
    # The first visit stands.
    assert (await service.get(clinic.owner, first.id)).status == "booked"
    # A cancelled visit is not repeated.
    with pytest.raises(AppointmentStateError):
        await service.repeat(clinic.owner, second.id, RepeatAppointment(every_weeks=2, times=2))
