import asyncio
from datetime import UTC, datetime, time, timedelta
from uuid import uuid4

import pytest
from pydantic import JsonValue, ValidationError
from sqlalchemy import update

from app.appointments.availability import AvailabilityService
from app.appointments.commands import (
    BookAppointment,
    LinkedBooking,
    RelatedChange,
    RepeatAppointment,
    SlotQuery,
)
from app.appointments.errors import (
    ServiceRequirementError,
    SlotUnavailableError,
    StaleAppointmentError,
)
from app.appointments.models import Appointment
from app.appointments.service import AppointmentService
from app.clinic.schemas import ScheduleWindow, ServiceCommand, WeeklySchedule
from app.clinic.service import ClinicService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import AuthorizationError, ValidationFailedError
from app.locations.schemas import CreateLocation
from app.locations.service import LocationService
from app.patients.schemas import CreatePatient
from app.patients.service import PatientService
from app.providers.schemas import CreateProvider
from app.providers.service import ProviderService
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from tests.integration.clinic import Clinic
from tests.integration.test_appointment_series import at
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


async def test_linked_atomicity_replay_and_tenant_specific_controls(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    settings = SettingsService(clinic.sessions)
    first = BookAppointment(
        provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=at(2, 10)
    )
    second = first.model_copy(update={"starts_at": at(2, 11)})
    group = LinkedBooking(visits=[first, second])
    key = str(uuid4())
    with pytest.raises(AuthorizationError):
        await appointments.book_linked(clinic.owner, group, key)
    await settings.save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {"linked_bookings_enabled": True, "max_occurrences": 3},
    )
    assert not (
        await settings.get(tenancy.context(tenancy.b))
    ).settings.scheduling.linked_bookings_enabled
    with pytest.raises(SlotUnavailableError):
        await appointments.book_linked(clinic.owner, LinkedBooking(visits=[first, first]), key)
    assert await clinic.rows(Appointment) == []
    a, b = await asyncio.gather(
        *(appointments.book_linked(clinic.owner, group, key) for _ in range(2))
    )
    assert a == b and len(a.booked) == 2
    assert {row.group_id for row in await clinic.rows(Appointment)} == {a.group_id}
    with pytest.raises(AuthorizationError):
        await appointments.repeat(clinic.owner, a.booked[0].id, RepeatAppointment(times=4))
    result = await appointments.repeat(
        clinic.owner,
        a.booked[0].id,
        RepeatAppointment(times=3, every_days=2, skip_dates=[at(4, 10).date()]),
    )
    assert result.skipped == [at(4, 10)]
    assert [row.starts_at for row in result.booked] == [at(6, 10)]


async def test_shared_room_is_locked_across_providers_and_matches_discovery(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    settings = SettingsService(clinic.sessions)
    location = await LocationService(uow).create(clinic.owner, CreateLocation(name="East"))
    staff = await ProviderService(uow).create(
        clinic.owner, CreateProvider(location_id=location.id, display_name="Sam")
    )
    other = await PatientService(uow).create(
        clinic.owner, CreatePatient(display_name="Taylor", phone="+919800000099")
    )
    directory = ClinicService(uow)
    await directory.set_schedule(
        clinic.owner,
        staff.id,
        WeeklySchedule(
            windows=[ScheduleWindow(weekday=day, starts=time(8), ends=time(20)) for day in range(7)]
        ),
    )
    service = await directory.save_service(
        clinic.owner, ServiceCommand(name="Private session", duration_minutes=30)
    )
    for target in [str(uuid4()), str(service.id)]:
        with pytest.raises(ValidationFailedError):
            await settings.save(
                tenancy.context(tenancy.b),
                SettingsSection.SCHEDULING,
                {
                    "resources": [{"name": "Room", "capacity": 1, "services": [target]}],
                },
            )
    await settings.save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {
            "resources": [{"name": "Room", "capacity": 1, "services": [str(service.id)]}],
            "overrides": [{"scope": "service", "target_id": str(service.id), "extra_minutes": 15}],
        },
    )
    appointments = AppointmentService(uow)
    results = await asyncio.gather(
        *[
            appointments.book(
                clinic.owner,
                BookAppointment(
                    provider_id=provider,
                    patient_id=patient,
                    service_id=service.id,
                    starts_at=at(2, 10),
                ),
                str(uuid4()),
            )
            for provider, patient in [(staff.id, other.id), (clinic.provider_id, clinic.patient_id)]
        ],
        return_exceptions=True,
    )
    assert sum(isinstance(value, SlotUnavailableError) for value in results) == 1
    saved = await clinic.rows(Appointment)
    assert len(saved) == 1 and saved[0].ends_at == at(2, 10) + timedelta(minutes=45)
    assert saved[0].service_ends_at == at(2, 10) + timedelta(minutes=30)
    free_staff = staff.id if saved[0].provider_id == clinic.provider_id else clinic.provider_id
    slots = await AvailabilityService(uow).slots(
        clinic.owner, free_staff, SlotQuery(starts_at=at(2, 10), ends_at=at(2, 12)), service.id
    )
    assert slots and all(slot.starts_at >= saved[0].ends_at for slot in slots)


async def test_prerequisites_require_actual_completion_and_valid_spacing(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    settings, appointments = SettingsService(clinic.sessions), AppointmentService(uow)
    directory = ClinicService(uow)
    prior = await directory.save_service(
        clinic.owner, ServiceCommand(name="Assessment", duration_minutes=30)
    )
    visit = await directory.save_service(
        clinic.owner, ServiceCommand(name="Session", duration_minutes=30)
    )
    rules: list[JsonValue] = [
        {
            "service_id": str(visit.id),
            "prior_service_id": str(prior.id),
            "minimum_days": 4,
            "valid_days": 10,
        },
        {"service_id": str(visit.id), "prior_service_id": str(visit.id), "minimum_days": 2},
    ]
    cycle: JsonValue = {"service_id": str(prior.id), "prior_service_id": str(visit.id)}
    with pytest.raises(ValidationFailedError):
        await settings.save(
            clinic.owner, SettingsSection.SCHEDULING, {"requirements": [*rules, cycle]}
        )
    await settings.save(clinic.owner, SettingsSection.SCHEDULING, {"requirements": rules})
    command = BookAppointment(
        patient_id=clinic.patient_id,
        provider_id=clinic.provider_id,
        service_id=visit.id,
        starts_at=at(4, 10),
    )

    async def offered() -> bool:
        return bool(
            await AvailabilityService(uow).slots(
                clinic.owner,
                clinic.provider_id,
                SlotQuery(starts_at=at(4, 10), ends_at=at(4, 11)),
                visit.id,
                beneficiary=clinic.patient_id,
            )
        )

    assert not await offered()
    assessment = await appointments.book(
        clinic.owner, command.model_copy(update={"service_id": prior.id, "starts_at": at(1, 10)})
    )
    assert not await offered()
    with pytest.raises(ServiceRequirementError):
        await appointments.book(clinic.owner, command)
    async with tenancy.admin.begin() as db:
        await set_tenant_scope(db, clinic.tenant_id)
        await db.execute(
            update(Appointment)
            .where(Appointment.id == assessment.id)
            .values(
                starts_at=at(-1, 10), ends_at=at(-1, 11), status="completed", outcome_at=at(-1, 11)
            )
        )
    assert await offered()
    await appointments.book(clinic.owner, command)
    for day in (2, 3, 5, 11):
        with pytest.raises(ServiceRequirementError):
            await appointments.book(
                clinic.owner, command.model_copy(update={"starts_at": at(day, 10)})
            )
    await appointments.book(clinic.owner, command.model_copy(update={"starts_at": at(6, 10)}))


async def test_group_move_and_partial_cancellation_are_atomic(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    appointments = AppointmentService(UnitOfWork(clinic.sessions))
    await SettingsService(clinic.sessions).save(
        clinic.owner, SettingsSection.SCHEDULING, {"linked_bookings_enabled": True}
    )
    visits = [
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=at(2, hour)
        )
        for hour in (10, 11, 12)
    ]
    group = await appointments.book_linked(
        clinic.owner, LinkedBooking(visits=visits[:2]), str(uuid4())
    )
    first, second = group.booked
    other = await appointments.book(clinic.owner, visits[2])
    key = str(uuid4())
    change = RelatedChange(
        scope="group", versions={first.id: 1, second.id: 1}, action="shift", offset_minutes=120
    )
    with pytest.raises(SlotUnavailableError):
        await appointments.change_related(clinic.owner, first.id, change, key)
    assert (await appointments.get(clinic.owner, second.id)).starts_at == at(2, 11)
    change.offset_minutes = -60
    moved = await appointments.change_related(clinic.owner, first.id, change, key)
    assert moved == await appointments.change_related(clinic.owner, first.id, change, key)
    assert [
        visit.starts_at for visit in await appointments.related(clinic.owner, first.id, "group")
    ] == [at(2, 9), at(2, 10)]
    for versions in [{first.id: 1}, {other.id: 1}]:
        with pytest.raises(StaleAppointmentError):
            await appointments.change_related(
                clinic.owner,
                first.id,
                RelatedChange(scope="group", versions=versions, action="cancel"),
                str(uuid4()),
            )
    await appointments.change_related(
        clinic.owner,
        first.id,
        RelatedChange(scope="group", versions={second.id: 2}, action="cancel"),
        str(uuid4()),
    )
    assert [v.id for v in await appointments.related(clinic.owner, first.id, "group")] == [first.id]
    assert (await appointments.get(clinic.owner, other.id)).status == "booked"


async def test_class_enrollment_and_last_seat_race(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = await ClinicService(uow).save_service(
        clinic.owner, ServiceCommand(name="Yoga", duration_minutes=30)
    )
    settings = SettingsService(clinic.sessions)
    rules: dict[str, JsonValue] = {
        "resources": [{"name": "Room", "capacity": 1, "services": [str(service.id)]}],
        "overrides": [{"scope": "service", "target_id": str(service.id), "class_capacity": 2}],
    }
    await settings.save(clinic.owner, SettingsSection.SCHEDULING, rules)
    appointments = AppointmentService(uow)
    start = at(2, 10)
    first = BookAppointment(
        provider_id=clinic.provider_id,
        patient_id=clinic.patient_id,
        service_id=service.id,
        starts_at=start,
    )
    anchor = await appointments.book(clinic.owner, first)
    assert anchor.class_id
    slots = AvailabilityService(uow)
    query = SlotQuery(starts_at=start, ends_at=at(2, 11))

    async def available() -> bool:
        found = await slots.slots(clinic.owner, clinic.provider_id, query, service.id)
        return any(row.starts_at == start for row in found)

    assert await available()
    with pytest.raises(SlotUnavailableError):
        await appointments.book(clinic.owner, first)
    contenders = [
        await PatientService(uow).create(
            clinic.owner, CreatePatient(display_name=name, phone=phone)
        )
        for name, phone in [("Jo", "+919800000096"), ("Kim", "+919800000097")]
    ]
    for change in [{"service_id": None}, {"starts_at": start + timedelta(minutes=5)}]:
        with pytest.raises(SlotUnavailableError):
            await appointments.book(
                clinic.owner, first.model_copy(update={"patient_id": contenders[0].id, **change})
            )
    outcomes = await asyncio.gather(
        *(
            appointments.book(clinic.owner, first.model_copy(update={"patient_id": person.id}))
            for person in contenders
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(row, SlotUnavailableError) for row in outcomes) == 1
    enrolled = await appointments.related(clinic.owner, anchor.id, "class")
    assert len(enrolled) == 2 and {v.class_id for v in enrolled} == {anchor.class_id}
    assert not await available()
    await appointments.change_related(
        clinic.owner,
        anchor.id,
        RelatedChange(scope="class", action="cancel", versions={anchor.id: anchor.version}),
        str(uuid4()),
    )
    assert await available()
    await settings.save(clinic.owner, SettingsSection.SCHEDULING, {"overrides": []})
    assert not await available()
    with pytest.raises(SlotUnavailableError):
        await appointments.book(clinic.owner, first)


async def test_months_anchor_and_exceptions(tenancy: TenancyFixture) -> None:
    rule = RepeatAppointment(every_months=1, times=3)
    anchor = datetime(2028, 1, 31, 9, 30, tzinfo=UTC)
    assert rule.occurrence(anchor, 1) == datetime(2028, 2, 29, 9, 30, tzinfo=UTC)
    assert rule.occurrence(anchor, 2) == datetime(2028, 3, 31, 9, 30, tzinfo=UTC)
    with pytest.raises(ValidationError):
        RepeatAppointment(times=4, every_months=2, every_days=10)
    clinic = await Clinic(tenancy).open()
    bookings = AppointmentService(UnitOfWork(clinic.sessions))
    start = at(3, 10)
    first = await bookings.book(
        clinic.owner,
        BookAppointment(
            provider_id=clinic.provider_id, patient_id=clinic.patient_id, starts_at=start
        ),
    )
    rule.skip_dates = [rule.occurrence(start, 1).date()]
    result = await bookings.repeat(clinic.owner, first.id, rule)
    assert len(result.skipped) == 1
    assert [v.starts_at for v in result.booked] == [rule.occurrence(start, 2)]


async def test_cleanup_blocks_provider_but_not_client_and_move_ignores_own_visit(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    location = await LocationService(uow).create(clinic.owner, CreateLocation(name="Annex"))
    staff = await ProviderService(uow).create(
        clinic.owner, CreateProvider(location_id=location.id, display_name="Sam")
    )
    directory = ClinicService(uow)
    await directory.set_schedule(
        clinic.owner,
        staff.id,
        WeeklySchedule(
            windows=[ScheduleWindow(weekday=day, starts=time(8), ends=time(20)) for day in range(7)]
        ),
    )
    service = await directory.save_service(
        clinic.owner, ServiceCommand(name="Treatment", duration_minutes=60, buffer_minutes=15)
    )
    appointments = AppointmentService(uow)
    command = BookAppointment(
        provider_id=clinic.provider_id,
        patient_id=clinic.patient_id,
        service_id=service.id,
        starts_at=at(2, 10),
    )
    first = await appointments.book(clinic.owner, command)
    assert first.service_ends_at == at(2, 11) and first.ends_at == at(2, 11) + timedelta(minutes=15)
    slots = await AvailabilityService(uow).slots(
        clinic.owner,
        clinic.provider_id,
        SlotQuery(starts_at=at(2, 10), ends_at=at(2, 12)),
        service.id,
        moving=first.id,
    )
    assert any(slot.starts_at == at(2, 10) + timedelta(minutes=30) for slot in slots)
    with pytest.raises(SlotUnavailableError):
        await appointments.book(clinic.owner, command.model_copy(update={"starts_at": at(2, 11)}))
    await appointments.book(
        clinic.owner, command.model_copy(update={"provider_id": staff.id, "starts_at": at(2, 11)})
    )


async def test_class_timetable_limits_new_visits_and_discovery_in_local_time(
    tenancy: TenancyFixture,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = await ClinicService(uow).save_service(
        clinic.owner, ServiceCommand(name="Class", duration_minutes=60)
    )
    start = at(4, 10) + timedelta(minutes=10)
    scheduled: dict[str, JsonValue] = {"weekday": start.weekday(), "starts": "10:10"}
    rule: dict[str, JsonValue] = {
        "scope": "service",
        "target_id": str(service.id),
        "class_capacity": 4,
        "class_times": [scheduled],
    }
    await SettingsService(clinic.sessions).save(
        clinic.owner, SettingsSection.SCHEDULING, {"overrides": [rule]}
    )
    query = SlotQuery(starts_at=at(4, 9), ends_at=at(4, 13))
    available = await AvailabilityService(uow).slots(
        clinic.owner, clinic.provider_id, query, service.id
    )
    assert [slot.starts_at for slot in available] == [start]
    visits = AppointmentService(uow)
    command = BookAppointment(
        patient_id=clinic.patient_id,
        provider_id=clinic.provider_id,
        service_id=service.id,
        starts_at=start,
    )
    with pytest.raises(SlotUnavailableError):
        await visits.book(clinic.owner, command.model_copy(update={"starts_at": at(4, 10)}))
    assert (await visits.book(clinic.owner, command)).class_id
    from app.settings.schemas import BookingOverride

    for bad in (
        [scheduled, scheduled],
        [{"weekday": 4, "starts": "13:01"}],
        [{"weekday": 7, "starts": "00:00"}],
    ):
        with pytest.raises(ValidationError):
            BookingOverride.model_validate({**rule, "class_times": bad})
