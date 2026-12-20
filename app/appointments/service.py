from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.appointments.availability import (
    AvailabilityService,
    appointment_duration,
    booking_window,
    lock_resources,
    require_service_history,
    reserve_seat,
    resource_busy,
)
from app.appointments.commands import (
    BookAppointment,
    CancelAppointment,
    CancelSeries,
    LinkedBooking,
    RecordVisit,
    RelatedChange,
    RelatedScope,
    RepeatAppointment,
    RescheduleAppointment,
    SlotQuery,
    WalkIn,
)
from app.appointments.errors import (
    AppointmentStateError,
    NotThisDoctorError,
    PastTimeError,
    ServiceRequirementError,
    SlotUnavailableError,
    StaleAppointmentError,
    TooLateToChangeError,
)
from app.appointments.models import Appointment, SessionPurchase
from app.appointments.queue import QueueView, WaitingPatient, minutes_since, todays_queues
from app.appointments.schemas import AppointmentView, ChangedVisits, LinkedResult, RepeatResult
from app.appointments.waitlist import offer_freed_time, pending_offer
from app.audit.events import AuditAction
from app.audit.service import AuditService
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, has_permission, require_permission
from app.calendar_sync.service import CalendarService
from app.core.database.unit_of_work import Transaction, UnitOfWork
from app.core.errors import ApplicationError, AuthorizationError, NotFoundError
from app.events.outbox import EventType
from app.notifications.appointments import (
    queue_appointment_messages,
    queue_feedback,
    queue_recall,
)

# Marked in from this long before the start, and until this long after it ends.
ARRIVE_EARLY = timedelta(hours=2)
ARRIVE_LATE = timedelta(hours=6)


class AppointmentService:
    def __init__(self, uow: UnitOfWork, calendar: CalendarService | None = None) -> None:
        self._uow = uow
        # When given, the provider's own calendar is asked once more just before booking.
        self._calendar = calendar

    async def _calendar_busy(
        self,
        context: RequestContext,
        provider_id: UUID,
        service_id: UUID | None,
        starts_at: datetime,
    ) -> bool:
        """Check external time before writing. A concurrent replay still wins over this result."""
        if self._calendar is None or starts_at <= datetime.now(UTC):
            return False
        try:
            async with self._uow.transaction(context) as tx:
                end, _, _ = await self._end(context, tx, provider_id, service_id, starts_at)
        except ApplicationError:
            # The transaction will recheck local constraints and report their precise errors.
            return False
        return bool(await self._calendar.busy_now(context.tenant_id, provider_id, starts_at, end))

    async def book(
        self,
        context: RequestContext,
        command: BookAppointment,
        idempotency_key: str | None = None,
        *,
        series_id: UUID | None = None,
        waitlist_offer: tuple[UUID, str, str] | None = None,
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER and context.patient_id is None:
            raise AuthorizationError()
        busy = await self._calendar_busy(
            context, command.provider_id, command.service_id, command.starts_at
        )
        try:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    idempotency_key, "appointment.book", command, AppointmentView
                )
                if replay is not None:
                    return replay
                if busy:
                    raise SlotUnavailableError()
                if waitlist_offer:
                    entry_id, contact, message_key = waitlist_offer
                    entry = await pending_offer(tx.appointments.session, context.tenant_id, contact)
                    if (
                        entry is None
                        or entry.id != entry_id
                        or entry.patient_id != command.patient_id
                        or entry.offered_provider_id != command.provider_id
                        or entry.offer_key != message_key
                        or (entry.offered_service_id or entry.service_id) != command.service_id
                        or entry.offered_starts_at != command.starts_at
                    ):
                        raise SlotUnavailableError()
                    entry.status = "booked"
                result = await self._insert(context, tx, command, series_id=series_id)
                return tx.idempotency.save(result)
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    async def _insert(
        self,
        context: RequestContext,
        tx: Transaction,
        command: BookAppointment,
        *,
        series_id: UUID | None = None,
        group_id: UUID | None = None,
    ) -> AppointmentView:
        if command.starts_at <= datetime.now(UTC):
            raise PastTimeError()
        patient = await tx.patients.get(command.patient_id)
        if (
            context.actor_type == ActorType.CALLER
            and command.patient_id != context.patient_id
            and (patient is None or patient.contact_patient_id != context.patient_id)
        ):
            # A caller books for themselves or someone they booked for before.
            raise AuthorizationError()
        if await tx.providers.get(command.provider_id) is None or patient is None:
            raise NotFoundError()
        end, service_end, class_id = await self._end(
            context,
            tx,
            command.provider_id,
            command.service_id,
            command.starts_at,
            patient_id=command.patient_id,
        )
        entity = await tx.appointments.add(
            Appointment(
                tenant_id=context.tenant_id,
                number=await tx.appointments.next_number(),
                provider_id=command.provider_id,
                patient_id=command.patient_id,
                service_id=command.service_id,
                visit_type=command.visit_type,
                reason=(command.reason or "").strip() or None,
                starts_at=command.starts_at,
                ends_at=end,
                service_ends_at=service_end,
                status="booked",
                version=1,
                series_id=series_id,
                group_id=group_id,
                class_id=class_id,
            )
        )
        AuditService(tx.audit).record(
            context, AuditAction.APPOINTMENT_CREATED, "appointment", entity.id
        )
        result = AppointmentView.model_validate(entity)
        tx.outbox.appointment(EventType.APPOINTMENT_CREATED, await self._for_calendar(tx, entity))
        # Booked again: a waiting "time for your next visit" text is not needed.
        if patient.phone:
            await tx.messages.cancel_recalls_to(patient.phone)
        # A repeat is told about with the first one; its reminder still goes.
        await queue_appointment_messages(tx, entity, "booked", notice=series_id is None)
        return result

    async def book_linked(
        self, context: RequestContext, command: LinkedBooking, key: str
    ) -> LinkedResult:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        busy = False
        if self._calendar is not None:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    key, "appointment.linked", command, LinkedResult
                )
                if replay is not None:
                    return replay
                if not (await tx.schedule.settings()).scheduling.linked_bookings_enabled:
                    raise AuthorizationError()
            for visit in command.visits:
                if await self._calendar_busy(
                    context, visit.provider_id, visit.service_id, visit.starts_at
                ):
                    busy = True
                    break
        try:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    key, "appointment.linked", command, LinkedResult
                )
                if replay is not None:
                    return replay
                rules = (await tx.schedule.settings()).scheduling
                if not rules.linked_bookings_enabled:
                    raise AuthorizationError()
                if busy:
                    raise SlotUnavailableError()
                if rules.resources or rules.requirements or rules.seat_limit > 1:
                    await lock_resources(tx, context.tenant_id)
                group_id = uuid4()
                booked = [
                    await self._insert(context, tx, visit, group_id=group_id)
                    for visit in command.visits
                ]
                return tx.idempotency.save(LinkedResult(group_id=group_id, booked=booked))
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    async def get(
        self, context: RequestContext, appointment_id: UUID, *, check_change: bool | None = None
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_READ)
        async with self._uow.transaction(context) as tx:
            entity = await self._get(tx, appointment_id)
            if check_change is not None:
                await self._require_notice(context, tx, entity, rescheduling=check_change)
            AuditService(tx.audit).record(
                context, AuditAction.APPOINTMENT_VIEWED, "appointment", entity.id
            )
            return (await self._views(context, tx, [entity]))[0]

    async def _views(
        self, context: RequestContext, tx: Transaction, entities: Sequence[Appointment]
    ) -> list[AppointmentView]:
        providers = await tx.providers.display_names({row.provider_id for row in entities})
        patients: dict[UUID, str] = {}
        contacts: dict[UUID, str] = {}
        if has_permission(context, Permission.PATIENT_READ):
            ids = {row.patient_id for row in entities}
            patients = await tx.patients.display_names(ids)
            contacts = await tx.patients.contacts(ids)
        services = await tx.schedule.service_names(
            {row.service_id for row in entities if row.service_id}
        )
        return [
            AppointmentView.model_validate(row).model_copy(
                update={
                    "provider_name": providers.get(row.provider_id),
                    "patient_name": patients.get(row.patient_id),
                    "booked_by_name": contacts.get(row.patient_id),
                    "service_name": services.get(row.service_id) if row.service_id else None,
                }
            )
            for row in entities
        ]

    async def list(
        self,
        context: RequestContext,
        limit: int,
        offset: int,
        *,
        status: str | tuple[str, ...] | None = None,
        provider_id: UUID | None = None,
        patient_id: UUID | None = None,
        starts_from: datetime | None = None,
        starts_to: datetime | None = None,
        newest_first: bool = False,
        number: int | None = None,
    ) -> list[AppointmentView]:
        require_permission(context, Permission.APPOINTMENT_READ)
        async with self._uow.transaction(context) as tx:
            entities = await tx.appointments.search(
                limit,
                offset,
                status=status,
                provider_id=provider_id,
                patient_id=patient_id,
                starts_from=starts_from,
                starts_to=starts_to,
                newest_first=newest_first,
                number=number,
            )
            AuditService(tx.audit).record(context, AuditAction.APPOINTMENTS_VIEWED, "appointments")
            return await self._views(context, tx, entities)

    async def repeat(
        self, context: RequestContext, appointment_id: UUID, command: RepeatAppointment
    ) -> RepeatResult:
        """The same visit again at a regular interval at the same time of day, with the same
        doctor and type. A time that is taken is left out and listed; the rest are booked.
        For the front desk: a caller books one visit at a time."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        async with self._uow.transaction(context) as tx:
            rules = (await tx.schedule.settings()).scheduling
            if not rules.recurrence_enabled or command.times > rules.max_occurrences:
                raise AuthorizationError()
            first = await self._get(tx, appointment_id, lock=True)
            if first.status != "booked":
                raise AppointmentStateError()
            first.series_id = first.series_id or first.id
            timezone = await tx.schedule.timezone(first.provider_id) or (
                (await tx.schedule.settings()).clinic.timezone
            )
            series, base = first.series_id, first.starts_at
            AuditService(tx.audit).record(
                context, AuditAction.APPOINTMENT_REPEATED, "appointment", first.id
            )
        local = base.astimezone(ZoneInfo(timezone))
        booked: list[AppointmentView] = []
        skipped: list[datetime] = []
        for step in range(1, command.times):
            # Wall-clock time kept across a clock change.
            occurrence = command.occurrence(local, step)
            starts_at = occurrence.astimezone(UTC)
            if (
                occurrence.date() in command.skip_dates
                or starts_at.astimezone(local.tzinfo) != occurrence
            ):
                skipped.append(starts_at)
                continue
            try:
                booked.append(
                    await self.book(
                        context,
                        BookAppointment(
                            provider_id=first.provider_id,
                            patient_id=first.patient_id,
                            service_id=first.service_id,
                            starts_at=starts_at,
                            visit_type=first.visit_type,  # pyright: ignore[reportArgumentType]
                            reason=first.reason,
                        ),
                        f"repeat:{series}:{int(starts_at.timestamp())}",
                        series_id=series,
                    )
                )
            except (
                SlotUnavailableError,
                PastTimeError,
                NotThisDoctorError,
                ServiceRequirementError,
            ):
                skipped.append(starts_at)
        # Idempotency receipts describe the original write, not subsequent moves/cancellations.
        if booked:
            async with self._uow.transaction(context) as tx:
                current = {
                    row.id: row
                    for row in await tx.appointments.session.scalars(
                        select(Appointment).where(
                            Appointment.tenant_id == context.tenant_id,
                            Appointment.id.in_([visit.id for visit in booked]),
                            Appointment.status == "booked",
                            Appointment.series_id == series,
                        )
                    )
                }
                confirmed: list[AppointmentView] = []
                for visit in booked:
                    row = current.get(visit.id)
                    if row and row.starts_at == visit.starts_at:
                        confirmed.append(AppointmentView.model_validate(row))
                    else:
                        skipped.append(visit.starts_at)
                booked = confirmed
        return RepeatResult(booked=booked, skipped=sorted(skipped))

    async def cancel_series(
        self, context: RequestContext, appointment_id: UUID, command: CancelSeries
    ) -> Sequence[AppointmentView]:
        """This visit and the later booked ones of its series, with one cancellation
        text for them all."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        async with self._uow.transaction(context) as tx:
            first = await self._get(tx, appointment_id)
            rows = (
                await tx.appointments.related(first, "series", lock=True)
                if first.series_id
                else [await self._get(tx, first.id, lock=True)]
            )
            if not any(row.id == first.id for row in rows):
                raise AppointmentStateError()
            self._require_mutable(first, command.expected_version)
            return [
                await self._cancel_visit(context, tx, row, notice=row.id == first.id)
                for row in rows
                if row.starts_at >= first.starts_at
            ]

    async def related(
        self, context: RequestContext, appointment_id: UUID, scope: RelatedScope
    ) -> Sequence[AppointmentView]:
        require_permission(context, Permission.APPOINTMENT_READ)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        async with self._uow.transaction(context) as tx:
            first = await self._get(tx, appointment_id)
            rows = await tx.appointments.related(first, scope)
            AuditService(tx.audit).record(context, AuditAction.APPOINTMENTS_VIEWED, "appointments")
            return await self._views(context, tx, rows)

    async def change_related(
        self, context: RequestContext, appointment_id: UUID, command: RelatedChange, key: str
    ) -> ChangedVisits:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        offset = timedelta(minutes=command.offset_minutes or 0)
        busy = False
        if offset and self._calendar is not None:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    key, "appointment.change_related", command, ChangedVisits, appointment_id
                )
                if replay is not None:
                    return replay
                anchor = await self._get(tx, appointment_id)
                visits = await tx.appointments.related(anchor, command.scope)
            for visit in visits:
                if visit.id in command.versions and await self._calendar_busy(
                    context, visit.provider_id, visit.service_id, visit.starts_at + offset
                ):
                    busy = True
                    break
        try:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    key, "appointment.change_related", command, ChangedVisits, appointment_id
                )
                if replay is not None:
                    return replay
                anchor = await self._get(tx, appointment_id)
                rules = (await tx.schedule.settings()).scheduling
                if (command.scope == "group" and not rules.linked_bookings_enabled) or (
                    command.scope == "series" and not rules.recurrence_enabled
                ):
                    raise AuthorizationError()
                if busy:
                    raise SlotUnavailableError()
                visits = await tx.appointments.related(anchor, command.scope, lock=True)
                chosen = [row for row in visits if row.id in command.versions]
                if len(chosen) != len(command.versions):
                    raise StaleAppointmentError()
                for row in chosen:
                    self._require_mutable(row, command.versions[row.id])
                # Move the leading edge first, freeing adjacent slots before reusing them.
                if offset > timedelta():
                    chosen.reverse()
                changes: list[AppointmentView] = []
                freed: list[tuple[Appointment, datetime]] = []
                for row in chosen:
                    if offset:
                        freed.append((row, row.starts_at))
                        result = await self._move_visit(
                            context, tx, row, row.starts_at + offset, row.version
                        )
                    else:
                        result = await self._cancel_visit(context, tx, row, notice=True)
                    changes.append(result)
                # Only match after all legs move. An adjacent visit may reuse a released slot.
                for visit, previous in freed:
                    await offer_freed_time(context, tx, visit, freed_start=previous)
                return tx.idempotency.save(ChangedVisits(visits=changes))
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    async def cancel(
        self,
        context: RequestContext,
        appointment_id: UUID,
        command: CancelAppointment,
        idempotency_key: str | None = None,
        *,
        notice: bool = True,
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        async with self._uow.transaction(context) as tx:
            replay = await tx.idempotency.replay(
                idempotency_key, "appointment.cancel", command, AppointmentView, appointment_id
            )
            if replay is not None:
                return replay
            entity = await self._get(tx, appointment_id, lock=True)
            if entity.status == "cancelled":
                return tx.idempotency.save(AppointmentView.model_validate(entity))
            self._require_mutable(entity, command.expected_version)
            await self._require_notice(context, tx, entity)
            return tx.idempotency.save(await self._cancel_visit(context, tx, entity, notice=notice))

    async def _cancel_visit(
        self, context: RequestContext, tx: Transaction, entity: Appointment, *, notice: bool
    ) -> AppointmentView:
        entity.status = "cancelled"
        entity.version += 1
        await tx.appointments.flush()
        AuditService(tx.audit).record(
            context, AuditAction.APPOINTMENT_CANCELLED, "appointment", entity.id
        )
        result = AppointmentView.model_validate(entity)
        tx.outbox.appointment(EventType.APPOINTMENT_CANCELLED, await self._for_calendar(tx, entity))
        await queue_appointment_messages(tx, entity, "cancelled", notice=notice)
        await offer_freed_time(context, tx, entity)
        return result

    async def _move_visit(
        self,
        context: RequestContext,
        tx: Transaction,
        entity: Appointment,
        starts_at: datetime,
        version: int,
    ) -> AppointmentView:
        self._require_mutable(entity, version)
        await self._require_notice(context, tx, entity, rescheduling=True)
        end, service_end, class_id = await self._end(
            context,
            tx,
            entity.provider_id,
            entity.service_id,
            starts_at,
            patient_id=entity.patient_id,
            exclude=entity.id,
        )
        if entity.starts_at == starts_at and entity.ends_at == end:
            return AppointmentView.model_validate(entity)
        entity.service_ends_at = service_end
        entity.starts_at, entity.ends_at, entity.class_id = starts_at, end, class_id
        entity.confirmed_at = None
        entity.version += 1
        await tx.appointments.flush()
        AuditService(tx.audit).record(
            context, AuditAction.APPOINTMENT_RESCHEDULED, "appointment", entity.id
        )
        result = AppointmentView.model_validate(entity)
        tx.outbox.appointment(
            EventType.APPOINTMENT_RESCHEDULED, await self._for_calendar(tx, entity)
        )
        await queue_appointment_messages(tx, entity, "rescheduled")
        return result

    async def reschedule(
        self,
        context: RequestContext,
        appointment_id: UUID,
        command: RescheduleAppointment,
        idempotency_key: str | None = None,
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        busy = False
        if command.starts_at > datetime.now(UTC) and self._calendar is not None:
            # The calendar is asked before the change is made, outside its transaction.
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    idempotency_key,
                    "appointment.reschedule",
                    command,
                    AppointmentView,
                    appointment_id,
                )
                if replay is not None:
                    return replay
                current = await self._get(tx, appointment_id)
            busy = await self._calendar_busy(
                context, current.provider_id, current.service_id, command.starts_at
            )
        try:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    idempotency_key,
                    "appointment.reschedule",
                    command,
                    AppointmentView,
                    appointment_id,
                )
                if replay is not None:
                    return replay
                if busy:
                    raise SlotUnavailableError()
                if command.starts_at <= datetime.now(UTC):
                    raise PastTimeError()
                entity = await self._get(tx, appointment_id, lock=True)
                previous = entity.starts_at
                moved = await self._move_visit(
                    context, tx, entity, command.starts_at, command.expected_version
                )
                if previous != command.starts_at:
                    await offer_freed_time(context, tx, entity, freed_start=previous)
                return tx.idempotency.save(moved)
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    @staticmethod
    async def _end(
        context: RequestContext,
        tx: Transaction,
        provider_id: UUID,
        service_id: UUID | None,
        starts_at: datetime,
        *,
        exclude: UUID | None = None,
        patient_id: UUID | None = None,
    ) -> tuple[datetime, datetime | None, UUID | None]:
        """When an appointment starting here ends, once the schedule and rules allow it."""
        settings = await tx.schedule.settings()
        calendar = await tx.schedule.calendar(provider_id, settings)
        if calendar is None:
            raise SlotUnavailableError()
        rules = settings.scheduling.for_booking(calendar.location_id, provider_id, service_id)
        earliest, latest = booking_window(context, rules, datetime.now(UTC))
        if starts_at < earliest or (latest is not None and starts_at > latest):
            raise SlotUnavailableError()
        minutes, cleanup = await appointment_duration(tx, rules, service_id, provider_id)
        if not calendar.scheduled(starts_at, rules.class_times):
            raise SlotUnavailableError()
        ends_at = calendar.require_bookable(starts_at, minutes)
        if patient_id is not None:
            await require_service_history(
                context, tx, patient_id, rules, service_id, starts_at, exclude
            )
        if await tx.schedule.calendar_busy(provider_id, starts_at, ends_at):
            raise SlotUnavailableError()
        class_id = await reserve_seat(
            context, tx, rules, provider_id, service_id, starts_at, ends_at, exclude
        )
        if await resource_busy(
            context,
            tx,
            rules,
            service_id,
            starts_at,
            ends_at,
            reserve=True,
            exclude=exclude,
            class_id=class_id,
        ):
            raise SlotUnavailableError()
        return ends_at, ends_at - timedelta(minutes=cleanup) if cleanup else None, class_id

    @staticmethod
    async def _for_calendar(tx: Transaction, entity: Appointment) -> AppointmentView:
        """The appointment as the worker writes it to a calendar.

        The patient's name is included only when the clinic chose to show it there.
        """
        view = AppointmentView.model_validate(entity)
        names: dict[str, str | None] = {}
        if entity.service_id is not None:
            names["service_name"] = (await tx.schedule.service_names({entity.service_id})).get(
                entity.service_id
            )
        if (
            not entity.class_id
            and (await tx.schedule.settings()).privacy.calendar_shows_patient_name
        ):
            names["patient_name"] = (await tx.patients.display_names({entity.patient_id})).get(
                entity.patient_id
            )
        return view.model_copy(update=names)

    @staticmethod
    async def _require_notice(
        context: RequestContext, tx: Transaction, entity: Appointment, *, rescheduling: bool = False
    ) -> None:
        """A patient changing their own booking must respect the clinic's notice rules."""
        if context.actor_type != ActorType.CALLER:
            return
        provider = await tx.providers.get(entity.provider_id)
        if not provider:
            raise TooLateToChangeError()
        rules = (await tx.schedule.settings()).scheduling.for_booking(
            provider.location_id, entity.provider_id, entity.service_id
        )
        notice = timedelta(minutes=rules.cancellation_notice_minutes)
        if (rescheduling and not rules.rescheduling_enabled) or (
            entity.starts_at - datetime.now(UTC) < notice
        ):
            raise TooLateToChangeError()

    async def queue(
        self, context: RequestContext, provider_id: UUID | None = None
    ) -> Sequence[QueueView]:
        """Each doctor's waiting room now: who arrived and waits, how long, and how far
        behind the doctor is running. Names only for those who may read patients."""
        require_permission(context, Permission.APPOINTMENT_READ)
        now = datetime.now(UTC)
        async with self._uow.transaction(context) as tx:
            queues = await todays_queues(tx, context.tenant_id, now, provider_id)
            doctors = await tx.providers.display_names(set(queues))
            names = (
                await tx.patients.display_names(
                    {row.patient_id for queue in queues.values() for row in queue.waiting}
                )
                if has_permission(context, Permission.PATIENT_READ)
                else {}
            )
            return [
                QueueView(
                    provider_id=queue.provider_id,
                    provider_name=doctors.get(queue.provider_id, ""),
                    running_late_minutes=queue.running_late(now),
                    waiting=[
                        WaitingPatient(
                            appointment_id=row.id,
                            patient_id=row.patient_id,
                            patient_name=names.get(row.patient_id),
                            starts_at=row.starts_at,
                            arrived_at=row.arrived_at or now,
                            waited_minutes=minutes_since(row.arrived_at or now, now),
                        )
                        for row in queue.waiting
                    ],
                    still_expected=len(queue.expected),
                )
                for queue in sorted(
                    queues.values(), key=lambda queue: doctors.get(queue.provider_id, "")
                )
            ]

    async def walk_in(
        self, context: RequestContext, command: WalkIn, key: str | None = None
    ) -> AppointmentView:
        """The doctor's next free time today, booked and marked arrived at once."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        now = datetime.now(UTC)
        async with self._uow.transaction(context) as tx:
            if replay := await tx.idempotency.replay(
                key, "appointment.walk_in", command, AppointmentView
            ):
                return replay
            settings = await tx.schedule.settings()
            if not settings.scheduling.walk_ins_enabled:
                raise AuthorizationError()
            timezone = await tx.schedule.timezone(command.provider_id) or settings.clinic.timezone
        local = now.astimezone(ZoneInfo(timezone))
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if now + timedelta(minutes=1) >= midnight.astimezone(UTC):
            raise SlotUnavailableError()
        slots = await AvailabilityService(self._uow).slots(
            context,
            command.provider_id,
            SlotQuery(starts_at=now + timedelta(minutes=1), ends_at=midnight.astimezone(UTC)),
            command.service_id,
        )
        if not slots:
            raise SlotUnavailableError()
        visit = BookAppointment(
            patient_id=command.patient_id,
            provider_id=command.provider_id,
            service_id=command.service_id,
            starts_at=slots[0].starts_at,
        )
        busy = await self._calendar_busy(
            context, visit.provider_id, visit.service_id, visit.starts_at
        )
        try:
            async with self._uow.transaction(context) as tx:
                if replay := await tx.idempotency.replay(
                    key, "appointment.walk_in", command, AppointmentView
                ):
                    return replay
                if not (await tx.schedule.settings()).scheduling.walk_ins_enabled:
                    raise AuthorizationError()
                if busy:
                    raise SlotUnavailableError()
                booked = await self._insert(context, tx, visit)
                entity = await self._get(tx, booked.id)
                entity.arrived_at = now
                entity.version += 1
                await tx.appointments.flush()
                AuditService(tx.audit).record(
                    context, AuditAction.APPOINTMENT_WALK_IN, "appointment", entity.id
                )
                return tx.idempotency.save((await self._views(context, tx, [entity]))[0])
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    async def record_visit(
        self, context: RequestContext, appointment_id: UUID, command: RecordVisit
    ) -> AppointmentView:
        """Mark what happened. Arrived: from two hours before until the day ends, the
        appointment stays booked. Seen or not come: once it has started; anything still
        waiting to be sent for it (a reminder) is dropped. Booked: undoes a mark."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        now = datetime.now(UTC)
        async with self._uow.transaction(context) as tx:
            entity = await self._get(tx, appointment_id, lock=True)
            if entity.version != command.expected_version:
                raise StaleAppointmentError()
            outcome = command.outcome
            purchase_id = entity.purchase_id if outcome == "booked" else command.purchase_id
            if purchase_id is not None:
                require_permission(context, Permission.PACKAGE_REDEEM)
                require_permission(context, Permission.PATIENT_READ)
                if context.actor_type != ActorType.USER or outcome == "arrived":
                    raise AuthorizationError()
                purchase = await tx.appointments.session.get(
                    SessionPurchase, purchase_id, with_for_update=True
                )
                if (
                    purchase is None
                    or purchase.tenant_id != context.tenant_id
                    or purchase.patient_id != entity.patient_id
                    or purchase.kind == "deposit"
                    or entity.service_id not in (purchase.service_id, *purchase.additional_services)
                ):
                    raise NotFoundError()
                if outcome == "booked":
                    # A prior cycle's debit cannot mint a current-period credit.
                    if entity.debit_invoice == purchase.invoice_id:
                        purchase.remaining += 1
                    entity.debit_invoice = None
                    entity.purchase_id = None
                elif (
                    not purchase.remaining
                    or purchase.status != "paid"
                    or purchase.expires_at is None
                    or purchase.expires_at <= now
                    or (outcome == "no_show" and not purchase.debit_no_show)
                ):
                    raise AppointmentStateError()
                else:
                    purchase.remaining -= 1
                    entity.purchase_id = purchase_id
                    entity.debit_invoice = purchase.invoice_id
            if outcome == "booked":
                if entity.status not in {"completed", "no_show"} and entity.arrived_at is None:
                    raise AppointmentStateError()
                if entity.status != "booked":
                    settings = await tx.schedule.settings()
                    provider = await tx.providers.get(entity.provider_id)
                    rules = settings.scheduling.for_booking(
                        provider.location_id if provider else None,
                        entity.provider_id,
                        entity.service_id,
                    )
                    entity.class_id = await reserve_seat(
                        context,
                        tx,
                        rules,
                        entity.provider_id,
                        entity.service_id,
                        entity.starts_at,
                        entity.ends_at,
                        entity.id,
                    )
                    if await resource_busy(
                        context,
                        tx,
                        rules,
                        entity.service_id,
                        entity.starts_at,
                        entity.ends_at,
                        reserve=True,
                        exclude=entity.id,
                        class_id=entity.class_id,
                    ):
                        raise SlotUnavailableError()
                entity.status, entity.outcome_at, entity.arrived_at = "booked", None, None
                action = AuditAction.APPOINTMENT_OUTCOME_UNDONE
                # A recall queued by the mark goes with it.
                await tx.messages.cancel_for_appointment(entity.id)
            elif entity.status != "booked":
                raise AppointmentStateError()
            elif outcome == "arrived":
                if (
                    not entity.starts_at - ARRIVE_EARLY
                    <= now
                    <= (entity.service_ends_at or entity.ends_at) + ARRIVE_LATE
                ):
                    raise AppointmentStateError()
                entity.arrived_at = now
                action = AuditAction.APPOINTMENT_ARRIVED
            else:
                if entity.starts_at > now + timedelta(minutes=15):
                    raise AppointmentStateError()
                if outcome == "no_show" and entity.arrived_at is not None:
                    raise AppointmentStateError()
                entity.status, entity.outcome_at = outcome, now
                action = (
                    AuditAction.APPOINTMENT_COMPLETED
                    if outcome == "completed"
                    else AuditAction.APPOINTMENT_NO_SHOW
                )
                await tx.messages.cancel_for_appointment(entity.id)
                if outcome == "completed":
                    await queue_recall(tx, entity, now)
                    await queue_feedback(tx, entity, now)
            entity.version += 1
            try:
                await tx.appointments.flush()
            except IntegrityError as exc:
                if getattr(exc.orig, "sqlstate", None) == "23P01":
                    raise SlotUnavailableError() from None
                raise
            AuditService(tx.audit).record(context, action, "appointment", entity.id)
            return AppointmentView.model_validate(entity)

    @staticmethod
    async def _get(tx: Transaction, identity: UUID, *, lock: bool = False) -> Appointment:
        entity = await tx.appointments.get(identity, lock=lock)
        if entity is None:
            raise NotFoundError()
        return entity

    @staticmethod
    def _require_mutable(entity: Appointment, expected_version: int) -> None:
        if entity.version != expected_version:
            raise StaleAppointmentError()
        if entity.status != "booked" or entity.starts_at <= datetime.now(UTC):
            raise AppointmentStateError()
