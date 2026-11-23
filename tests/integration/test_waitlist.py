"""The waitlist end to end: a cancelled time is texted to those waiting for it, the
first "yes" books it, and the next "yes" hears it has gone."""

from datetime import timedelta
from uuid import UUID, uuid4

from app.appointments.commands import BookAppointment, CancelAppointment
from app.appointments.service import AppointmentService
from app.appointments.waitlist import WaitlistEntry, new_entry
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.models import Conversation
from app.messaging.replies import answer_reminder_reply
from app.notifications.models import OutboundMessage
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from tests.evals.harness import EvalClinic
from tests.integration.test_appointment_numbers import at
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy

FIRST, SECOND = "+919811111111", "+919822222222"


async def test_a_cancelled_time_goes_to_those_waiting(tenancy: TenancyFixture) -> None:
    clinic = await EvalClinic(tenancy).open()
    tenant = clinic.tenant_id
    patients = PatientService(UnitOfWork(clinic.sessions))
    waiting = [
        await patients.create(clinic.owner, CreatePatient(display_name=name, phone=phone))
        for name, phone in (("Nayna Patel", FIRST), ("Ravi Shah", SECOND))
    ]
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    starts = at(3, 10)
    booked = await appointments.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=starts
        ),
        f"wl-{uuid4().hex}",
    )
    conversations: dict[str, UUID] = {}
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        for patient, phone in zip(waiting, (FIRST, SECOND), strict=True):
            session.add(
                new_entry(
                    tenant, patient.id, phone, starts.date() - timedelta(days=1), starts.date()
                )
            )
            conversation = Conversation(
                id=uuid4(),
                tenant_id=tenant,
                channel="sms",
                contact=phone,
                clinic_number=clinic.number,
                patient_id=patient.id,
            )
            session.add(conversation)
            conversations[phone] = conversation.id

    await appointments.cancel(
        clinic.owner,
        booked.id,
        CancelAppointment(expected_version=booked.version),
        f"wl-cancel-{uuid4().hex}",
    )
    offers = [row for row in await clinic.rows(OutboundMessage) if row.kind == "waitlist_offer"]
    assert sorted(row.recipient for row in offers) == [FIRST, SECOND]

    async def reply(phone: str) -> str | None:
        return await answer_reminder_reply(
            clinic.sessions,
            tenant,
            conversations[phone],
            phone,
            "YES",
            "en",
        )

    first = await reply(SECOND)
    assert first is not None and first.startswith("Done")
    second = await reply(FIRST)
    assert second is not None and "taken" in second
    entries = {row.contact: row.status for row in await clinic.rows(WaitlistEntry)}
    assert entries == {SECOND: "booked", FIRST: "waiting"}
    rebooked = [
        row
        for row in await appointments.list(clinic.owner, 10, 0, status="booked")
        if row.starts_at == starts
    ]
    assert [row.patient_id for row in rebooked] == [waiting[1].id]
