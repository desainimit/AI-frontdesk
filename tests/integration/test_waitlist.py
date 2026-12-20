"""The waitlist end to end: a cancelled time is texted to those waiting for it, the
first "yes" books it, and the next "yes" hears it has gone."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.appointments.commands import BookAppointment, CancelAppointment, RescheduleAppointment
from app.appointments.service import AppointmentService
from app.appointments.waitlist import WaitlistEntry, WaitlistOpening, new_entry, offer_sendable
from app.clinic.schemas import ServiceCommand
from app.clinic.service import ClinicService
from app.core.database.rls import set_tenant_scope
from app.core.database.session import Database
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.models import Conversation
from app.messaging.recovery import advance_offers
from app.messaging.replies import answer_reminder_reply
from app.notifications.models import OutboundMessage
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from tests.evals.harness import EvalClinic
from tests.integration.test_appointment_numbers import at
from tests.integration.test_support_access import application
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy

FIRST, SECOND = "+919811111111", "+919822222222"


@pytest.mark.parametrize("move", [False, True])
async def test_a_cancelled_time_goes_to_those_waiting(tenancy: TenancyFixture, move: bool) -> None:
    clinic = await EvalClinic(tenancy).open()
    tenant = clinic.tenant_id
    patients = PatientService(UnitOfWork(clinic.sessions))
    waiting = [
        await patients.create(clinic.owner, CreatePatient(display_name=name, phone=phone))
        for name, phone in (("Nayna Patel", FIRST), ("Ravi Shah", SECOND))
    ]
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    starts = at(3, 10)
    service = (
        await ClinicService(UnitOfWork(clinic.sessions)).save_service(
            clinic.owner, ServiceCommand(name="Consultation", duration_minutes=60)
        )
        if move
        else None
    )
    booked = await appointments.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id,
            patient_id=clinic.patient_id,
            starts_at=starts,
            service_id=service.id if service else None,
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

    if move:
        await appointments.reschedule(
            clinic.owner,
            booked.id,
            RescheduleAppointment(starts_at=at(3, 12), expected_version=booked.version),
        )
    else:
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

    assert tenancy.settings.worker_database_url is not None
    worker = Database(
        tenancy.settings.model_copy(update={"database_url": tenancy.settings.worker_database_url})
    )

    async def sendable() -> bool:
        async with worker.session_factory.begin() as session:
            await set_tenant_scope(session, tenant)
            offer = next(item for item in offers if item.recipient == SECOND)
            return await offer_sendable(session, tenant, offer.dedupe_key, offer.recipient)

    assert await sendable()
    await worker.close()
    assert await reply(SECOND) is None
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        for row in offers:
            sent = await session.get(OutboundMessage, row.id)
            assert sent is not None
            sent.status, sent.sent_at = "sent", datetime.now(UTC)
    first = await reply(SECOND)
    assert first is not None and first.startswith("Done")
    assert not await sendable()
    await worker.close()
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
    if service:
        assert rebooked[0].service_id == service.id
        assert all("Consultation" in offer.body for offer in offers)


async def test_expired_round_moves_once_and_stops_when_rebooked(
    tenancy: TenancyFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clinic = await EvalClinic(tenancy).open()
    tenant = clinic.tenant_id
    await SettingsService(clinic.sessions).save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {"successive_offers": True, "offer_recipients": 1, "waitlist_enabled": True},
    )
    patients = PatientService(UnitOfWork(clinic.sessions))
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    starts = at(3, 10)
    command = BookAppointment(
        provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=starts
    )
    visit = await appointments.book(clinic.owner, command)
    for index, phone in enumerate([FIRST, SECOND, "+919833333333"]):
        patient = await patients.create(
            clinic.owner, CreatePatient(display_name="Guest " + str(index), phone=phone)
        )
        async with clinic.sessions.begin() as session:
            await set_tenant_scope(session, tenant)
            session.add(new_entry(tenant, patient.id, phone, starts.date(), starts.date()))
    await appointments.cancel(
        clinic.owner, visit.id, CancelAppointment(expected_version=visit.version)
    )

    async def expire() -> None:
        past = datetime.now(UTC) - timedelta(seconds=1)
        async with clinic.sessions.begin() as session:
            await set_tenant_scope(session, tenant)
            await session.execute(update(WaitlistOpening).values(due_at=past))
            await session.execute(
                update(WaitlistEntry)
                .where(WaitlistEntry.status == "offered")
                .values(offer_expires_at=past)
            )
        async with clinic.sessions.begin() as session:
            await set_tenant_scope(session, tenancy.b.tenant_id)
            assert await session.scalar(select(WaitlistOpening)) is None
        await asyncio.gather(advance_offers(clinic.sessions), advance_offers(clinic.sessions))

    async def recipients() -> list[str]:
        return sorted(
            row.recipient
            for row in await clinic.rows(OutboundMessage)
            if row.kind == "waitlist_offer"
        )

    assert await recipients() == [FIRST]

    async def failed(*args: object) -> None:
        raise RuntimeError("simulated failed offer")

    with monkeypatch.context() as patch:
        patch.setattr("app.messaging.recovery.offer_freed_time", failed)
        await expire()
        async with clinic.sessions.begin() as db:
            await set_tenant_scope(db, tenant)
            due = await db.scalar(select(WaitlistOpening.due_at))
            assert due and due > datetime.now(UTC)
    await expire()
    assert await recipients() == [FIRST, SECOND]
    await appointments.book(clinic.owner, command)
    assert tenancy.settings.worker_database_url is not None
    worker = Database(
        tenancy.settings.model_copy(update={"database_url": tenancy.settings.worker_database_url})
    )
    try:
        delayed = next(
            row
            for row in await clinic.rows(OutboundMessage)
            if row.kind == "waitlist_offer" and row.recipient == SECOND
        )
        async with worker.session_factory.begin() as session:
            await set_tenant_scope(session, tenant)
            assert not await offer_sendable(session, tenant, delayed.dedupe_key, delayed.recipient)
    finally:
        await worker.close()
    await expire()
    assert await recipients() == [FIRST, SECOND]
    async with clinic.sessions.begin() as session:
        await set_tenant_scope(session, tenant)
        assert await session.scalar(select(WaitlistOpening)) is None


async def test_rank_and_channel_are_tenant_scoped(tenancy: TenancyFixture) -> None:
    clinic = await EvalClinic(tenancy).open()
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    starts = at(3, 10)
    visit = await appointments.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id,
            patient_id=clinic.patient_id,
            starts_at=starts,
        ),
    )
    for name, phone in (("Pat", FIRST), ("Lee", SECOND)):
        patient = await PatientService(UnitOfWork(clinic.sessions)).create(
            clinic.owner, CreatePatient(display_name=name, phone=phone)
        )
        async with clinic.sessions.begin() as db:
            await set_tenant_scope(db, clinic.tenant_id)
            entry = new_entry(clinic.tenant_id, patient.id, phone, starts.date(), starts.date())
            db.add(entry)
            db.add(
                Conversation(
                    tenant_id=clinic.tenant_id,
                    channel="sms",
                    via="whatsapp",
                    contact=phone,
                    clinic_number=clinic.number,
                    patient_id=patient.id,
                    whatsapp_until=datetime.now(UTC) + timedelta(hours=6),
                )
            )
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test/api/v1/",
            headers=tenancy.a.headers,
        ) as client,
    ):
        route = f"waitlist/{entry.id}/priority"
        body = {"priority": 90, "expected": 0}
        assert (await client.post(route, json=body)).status_code == 409
        for owner in (clinic.owner, tenancy.context(tenancy.b)):
            await SettingsService(clinic.sessions).save(
                owner,
                SettingsSection.SCHEDULING,
                {
                    "waitlist_enabled": True,
                    "offer_recipients": 1,
                    "waitlist_priority": "staff",
                    "waitlist_prefer_whatsapp": True,
                },
            )
        assert (await client.post(route, json=body, headers=tenancy.b.headers)).status_code == 404
        assert (await client.post(route, json=body)).status_code == 204
        assert (await client.post(route, json=body)).status_code == 409
        assert (await client.get("waitlist")).json()[0]["id"] == str(entry.id)
    await appointments.cancel(
        clinic.owner, visit.id, CancelAppointment(expected_version=visit.version)
    )
    offers = [row for row in await clinic.rows(OutboundMessage) if row.kind == "waitlist_offer"]
    assert [(row.recipient, row.via) for row in offers] == [(SECOND, "whatsapp")]
