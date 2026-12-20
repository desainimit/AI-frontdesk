from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from app.appointments.commands import SlotQuery
from app.appointments.errors import (
    NotThisDoctorError,
    ServiceRequirementError,
    SlotUnavailableError,
)
from app.appointments.models import Appointment
from app.appointments.schemas import Slot
from app.appointments.slots import available_slots
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import Transaction, UnitOfWork
from app.core.errors import NotFoundError
from app.settings.schemas import SchedulingSettings


async def appointment_duration(
    tx: Transaction,
    rules: SchedulingSettings,
    service_id: UUID | None,
    provider_id: UUID | None = None,
) -> tuple[int, int]:
    """Reserved minutes and cleanup minutes; the clinic's usual length without one.
    A type only some doctors do is refused for anyone else."""
    extra = next(
        (
            rule.extra_minutes
            for rule in reversed(rules.overrides)
            if rule.extra_minutes is not None
        ),
        0,
    )
    if service_id is None:
        return rules.default_appointment_minutes + extra, extra
    service = await tx.schedule.service(service_id)
    if service is None or not service.is_active:
        raise NotFoundError()
    if provider_id is not None and service.provider_ids and provider_id not in service.provider_ids:
        raise NotThisDoctorError()
    return service.duration_minutes + service.buffer_minutes + extra, service.buffer_minutes + extra


def booking_window(
    context: RequestContext, rules: SchedulingSettings, now: datetime
) -> tuple[datetime, datetime | None]:
    """Earliest and latest start a booking may have.

    The clinic's notice and how-far-ahead rules are for patients booking through the
    receptionist. Staff may book any future time.
    """
    if context.actor_type != ActorType.CALLER:
        return now, None
    if any(item.staff_only for item in rules.overrides):
        raise NotThisDoctorError()
    return (
        now + timedelta(minutes=rules.minimum_notice_minutes),
        now + timedelta(days=rules.booking_horizon_days),
    )


def full_intervals(
    times: list[tuple[datetime, datetime]], capacity: int
) -> list[tuple[datetime, datetime]]:
    # End and start at the same instant cancel out for half-open reservations.
    changes: Counter[datetime] = Counter()
    for start, end in times:
        changes[start] += 1
        changes[end] -= 1
    occupied = 0
    full: list[tuple[datetime, datetime]] = []
    since: datetime | None = None
    for instant, delta in sorted(changes.items()):
        occupied += delta
        if occupied >= capacity and since is None:
            since = instant
        elif occupied < capacity and since is not None:
            full.append((since, instant))
            since = None
    return full


async def lock_resources(tx: Transaction, tenant_id: UUID) -> None:
    # Acquire before the appointment counter, even for a group whose first leg has no pool.
    await tx.appointments.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"resources:{tenant_id}"},
    )


async def require_service_history(
    context: RequestContext,
    tx: Transaction,
    patient_id: UUID,
    rules: SchedulingSettings,
    service_id: UUID | None,
    start: datetime,
    exclude: UUID | None = None,
) -> None:
    if not any(rule.service_id == service_id for rule in rules.requirements):
        return
    await lock_resources(tx, context.tenant_id)
    if not await eligible_times(context, tx, patient_id, rules, service_id, {start}, exclude):
        raise ServiceRequirementError()


async def eligible_times(
    context: RequestContext,
    tx: Transaction,
    patient_id: UUID,
    rules: SchedulingSettings,
    service_id: UUID | None,
    starts: set[datetime],
    exclude: UUID | None = None,
) -> set[datetime]:
    """One history lookup per rule kind for the entire search, rechecked under lock on write."""
    if not starts or not service_id:
        return starts
    required = {
        rule.prior_service_id: rule for rule in rules.requirements if rule.service_id == service_id
    }
    db = tx.appointments.session
    scope = (Appointment.tenant_id == context.tenant_id, Appointment.patient_id == patient_id)
    if interval := required.pop(service_id, None):
        gap = timedelta(days=interval.minimum_days)
        nearby = select(Appointment.starts_at).where(
            *scope,
            Appointment.status.in_(("booked", "completed")),
            Appointment.service_id == service_id,
            Appointment.starts_at > min(starts) - gap,
            Appointment.starts_at < max(starts) + gap,
        )
        if exclude is not None:
            nearby = nearby.where(Appointment.id != exclude)
        for taken in await db.scalars(nearby):
            starts = {start for start in starts if abs(start - taken) >= gap}
    if not required or not starts:
        return starts
    rows = await db.execute(
        select(Appointment.service_id, func.max(Appointment.starts_at))
        .where(
            *scope,
            Appointment.status == "completed",
            Appointment.starts_at <= max(starts),
            Appointment.service_id.in_(required.keys()),
        )
        .group_by(Appointment.service_id)
    )
    history = {identity: at for identity, at in rows}
    for identity, rule in required.items():
        prior = history.get(identity)
        if prior is None:
            return set()
        starts = {
            start
            for start in starts
            if start - prior >= timedelta(days=rule.minimum_days)
            and (not rule.valid_days or start - prior <= timedelta(days=rule.valid_days))
        }
    return starts


async def reserve_seat(
    context: RequestContext,
    tx: Transaction,
    rules: SchedulingSettings,
    provider: UUID,
    service: UUID | None,
    start: datetime,
    end: datetime,
    exclude: UUID | None,
) -> UUID | None:
    if rules.seat_limit == 1 or service is None:
        return None
    await lock_resources(tx, context.tenant_id)
    rows = [row for row in await tx.appointments.between(provider, start, end) if row.id != exclude]
    if not rows:
        return uuid4()
    if len(rows) >= rules.seat_limit or any(
        not row.class_id
        or row.service_id != service
        or row.starts_at != start
        or row.ends_at != end
        for row in rows
    ):
        raise SlotUnavailableError()
    return rows[0].class_id


async def resource_busy(
    context: RequestContext,
    tx: Transaction,
    rules: SchedulingSettings,
    service_id: UUID | None,
    start: datetime,
    end: datetime,
    *,
    reserve: bool = False,
    class_id: UUID | None = None,
    exclude: UUID | None = None,
) -> list[tuple[datetime, datetime]]:
    pools = [pool for pool in rules.resources if service_id in pool.services]
    if not pools:
        return []
    db = tx.appointments.session
    if reserve:
        await lock_resources(tx, context.tenant_id)
    # A single class consumes a room once, independently of its enrollment.
    query = (
        select(
            Appointment.service_id,
            Appointment.starts_at,
            Appointment.ends_at,
            func.coalesce(Appointment.class_id, Appointment.id),
        )
        .distinct()
        .where(
            Appointment.tenant_id == context.tenant_id,
            Appointment.status == "booked",
            Appointment.service_id.in_({identity for pool in pools for identity in pool.services}),
            Appointment.starts_at < end,
            Appointment.ends_at > start,
        )
    )
    if exclude:
        query = query.where(Appointment.id != exclude)
    if class_id:
        query = query.where(Appointment.class_id.is_distinct_from(class_id))
    rows = (await db.execute(query)).all()
    return [
        period
        for pool in pools
        for period in full_intervals(
            [(a, b) for identity, a, b, _ in rows if identity in pool.services], pool.capacity
        )
    ]


class AvailabilityService:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def slots(
        self,
        context: RequestContext,
        provider_id: UUID,
        query: SlotQuery,
        service_id: UUID | None = None,
        *,
        beneficiary: UUID | None = None,
        moving: UUID | None = None,
    ) -> list[Slot]:
        require_permission(context, Permission.DIRECTORY_READ)
        async with self._uow.transaction(context) as tx:
            if beneficiary and context.actor_type != ActorType.CALLER:
                require_permission(context, Permission.PATIENT_READ)
                if not await tx.patients.get(beneficiary):
                    raise NotFoundError()
            if moving:
                require_permission(context, Permission.APPOINTMENT_WRITE)
                require_permission(context, Permission.APPOINTMENT_READ)
                current = await tx.appointments.get(moving)
                if (
                    not current
                    or (beneficiary is not None and current.patient_id != beneficiary)
                    or current.provider_id != provider_id
                    or current.service_id != service_id
                    or current.status != "booked"
                ):
                    raise NotFoundError()
                beneficiary = current.patient_id
            if (
                context.actor_type == ActorType.CALLER
                and beneficiary
                and beneficiary != context.patient_id
            ):
                person = await tx.patients.get(beneficiary)
                if (
                    not context.patient_id
                    or not person
                    or person.contact_patient_id != context.patient_id
                ):
                    raise NotFoundError()
            found = await self._slots(
                context, tx, provider_id, query, service_id, beneficiary, moving
            )
            if found is None:
                raise NotFoundError()
            return found

    async def slots_for_each(
        self,
        context: RequestContext,
        provider_ids: list[UUID],
        query: SlotQuery,
        service_id: UUID | None = None,
    ) -> dict[UUID, list[Slot]]:
        """Free times for several providers at once, in one transaction: which doctors
        can see the person in this range. A provider who is gone is left out."""
        require_permission(context, Permission.DIRECTORY_READ)
        found: dict[UUID, list[Slot]] = {}
        async with self._uow.transaction(context) as tx:
            for provider_id in provider_ids:
                try:
                    slots = await self._slots(context, tx, provider_id, query, service_id)
                except NotThisDoctorError:
                    # They do not do this kind of visit: not one of the doctors to ask.
                    continue
                if slots is not None:
                    found[provider_id] = slots
        return found

    @staticmethod
    async def _slots(
        context: RequestContext,
        tx: Transaction,
        provider_id: UUID,
        query: SlotQuery,
        service_id: UUID | None,
        beneficiary: UUID | None = None,
        moving: UUID | None = None,
    ) -> list[Slot] | None:
        settings = await tx.schedule.settings()
        calendar = await tx.schedule.calendar(provider_id, settings)
        if calendar is None:
            return None
        rules = settings.scheduling.for_booking(calendar.location_id, provider_id, service_id)
        minutes, cleanup = await appointment_duration(tx, rules, service_id, provider_id)
        try:
            earliest, latest = booking_window(context, rules, datetime.now(UTC))
        except NotThisDoctorError:
            return []
        starts_at = max(query.starts_at, earliest)
        ends_at = min(query.ends_at, latest) if latest else query.ends_at
        if ends_at <= starts_at:
            return []
        occupied = [
            item
            for item in await tx.appointments.between(provider_id, starts_at, ends_at)
            if item.id != moving
        ]
        # Booked here, or taken in the provider's own calendar.
        external = await tx.schedule.calendar_busy(provider_id, starts_at, ends_at)
        busy = sorted(
            [(row.starts_at, row.ends_at) for row in occupied]
            + external
            + await resource_busy(
                context, tx, rules, service_id, starts_at, ends_at, exclude=moving
            )
        )
        timetable = rules.class_times
        free = available_slots(
            calendar,
            busy,
            starts_at=starts_at,
            ends_at=ends_at,
            minutes=minutes,
            interval_minutes=5 if timetable else rules.start_interval_minutes,
        )
        if cleanup:
            for slot in free:
                slot.service_ends_at = slot.ends_at - timedelta(minutes=cleanup)
        counts = Counter(row.class_id for row in occupied)
        seen: set[UUID] = set()
        for row in occupied if rules.seat_limit > 1 else []:
            if (
                not row.class_id
                or row.class_id in seen
                or row.service_id != service_id
                or counts[row.class_id] >= rules.seat_limit
                or row.starts_at < starts_at
                or row.ends_at > ends_at
                or any(a < row.ends_at and b > row.starts_at for a, b in external)
            ):
                continue
            seen.add(row.class_id)
            try:
                if calendar.require_bookable(row.starts_at, minutes) == row.ends_at:
                    free.append(
                        Slot(
                            starts_at=row.starts_at,
                            ends_at=row.ends_at,
                            service_ends_at=row.service_ends_at,
                        )
                    )
            except SlotUnavailableError:
                continue
        if timetable:
            free = [slot for slot in free if calendar.scheduled(slot.starts_at, timetable)]
        patient = beneficiary or context.patient_id
        if patient and rules.requirements:
            eligible = await eligible_times(
                context, tx, patient, rules, service_id, {slot.starts_at for slot in free}, moving
            )
            free = [slot for slot in free if slot.starts_at in eligible]
        return sorted(free, key=lambda slot: slot.starts_at)
