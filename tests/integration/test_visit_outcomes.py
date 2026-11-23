"""The front desk marks what happened to an appointment: arrived, seen, didn't come,
or a mark taken back. A visit not yet started cannot be marked; a stale screen is
refused; reminders still waiting are dropped once it is over."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from app.appointments.commands import BookAppointment, RecordVisit
from app.appointments.errors import AppointmentStateError, StaleAppointmentError
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.notifications.models import OutboundMessage
from tests.evals.harness import EvalClinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def at(days: int, hour: int) -> datetime:
    return (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def test_the_front_desk_marks_what_happened(tenancy: TenancyFixture) -> None:
    clinic = await EvalClinic(tenancy).open()
    service = AppointmentService(UnitOfWork(clinic.sessions))
    booked = await service.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=at(3, 10)
        ),
        f"visit-{uuid4().hex}",
    )
    # Days away: nothing has happened yet.
    with pytest.raises(AppointmentStateError):
        await service.record_visit(
            clinic.owner, booked.id, RecordVisit(outcome="completed", expected_version=1)
        )

    # It started twenty minutes ago (moved back in time the only way it can be).
    now = datetime.now(UTC)
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, clinic.owner.tenant_id)
        await session.execute(
            update(Appointment)
            .where(Appointment.id == booked.id)
            .values(starts_at=now - timedelta(minutes=20), ends_at=now - timedelta(minutes=5))
        )

    arrived = await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="arrived", expected_version=1)
    )
    assert arrived.status == "booked" and arrived.arrived_at is not None
    # Someone who came is not a no-show.
    with pytest.raises(AppointmentStateError):
        await service.record_visit(
            clinic.owner, booked.id, RecordVisit(outcome="no_show", expected_version=2)
        )
    seen = await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="completed", expected_version=2)
    )
    assert seen.status == "completed" and seen.outcome_at is not None
    # A screen showing the old version is refused rather than overwriting.
    with pytest.raises(StaleAppointmentError):
        await service.record_visit(
            clinic.owner, booked.id, RecordVisit(outcome="booked", expected_version=2)
        )
    undone = await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="booked", expected_version=3)
    )
    assert undone.status == "booked" and undone.arrived_at is None
    missed = await service.record_visit(
        clinic.owner, booked.id, RecordVisit(outcome="no_show", expected_version=4)
    )
    assert missed.status == "no_show"
    # Nothing is left waiting to be sent for a visit that is over.
    waiting = [
        row
        for row in await clinic.rows(OutboundMessage)
        if row.appointment_id == booked.id and row.status == "queued"
    ]
    assert waiting == []
    # Filtered lists know the new states.
    assert [row.id for row in await service.list(clinic.owner, 10, 0, status="no_show")] == [
        booked.id
    ]
