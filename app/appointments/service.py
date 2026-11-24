from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from app.appointments.availability import (
    AvailabilityService,
    appointment_minutes,
    booking_window,
)
from app.appointments.commands import (
    BookAppointment,
    CancelAppointment,
    CancelSeries,
    RecordVisit,
    RepeatAppointment,
    RescheduleAppointment,
    SlotQuery,
    WalkIn,
)
from app.appointments.errors import (
    AppointmentStateError,
    NotThisDoctorError,
    PastTimeError,
    SlotUnavailableError,
    StaleAppointmentError,
    TooLateToChangeError,
)
from app.appointments.models import Appointment
from app.appointments.queue import QueueView, WaitingPatient, minutes_since, todays_queues
from app.appointments.schemas import AppointmentView, RepeatResult
from app.appointments.waitlist import offer_freed_time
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

    async def _check_calendar_now(
        self,
        context: RequestContext,
        provider_id: UUID,
        service_id: UUID | None,
        starts_at: datetime,
    ) -> None:
        """Refuse a time the provider's calendar has taken since the last sync."""
        if self._calendar is None:
            return
        try:
            async with self._uow.transaction(context) as tx:
                end = await self._end(context, tx, provider_id, service_id, starts_at)
        except ApplicationError:
            # Not bookable for another reason; the booking itself says which.
            return
        if await self._calendar.busy_now(context.tenant_id, provider_id, starts_at, end):
            raise SlotUnavailableError()

    async def book(
        self,
        context: RequestContext,
        command: BookAppointment,
        idempotency_key: str | None = None,
        *,
        series_id: UUID | None = None,
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER and context.patient_id is None:
            raise AuthorizationError()
        if command.starts_at > datetime.now(UTC):
            await self._check_calendar_now(
                context, command.provider_id, command.service_id, command.starts_at
            )
        try:
            async with self._uow.transaction(context) as tx:
                replay = await tx.idempotency.replay(
                    idempotency_key, "appointment.book", command, AppointmentView
                )
                if replay is not None:
                    return replay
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
                end = await self._end(
                    context, tx, command.provider_id, command.service_id, command.starts_at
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
                        status="booked",
                        version=1,
                        series_id=series_id,
                    )
                )
                AuditService(tx.audit).record(
                    context, AuditAction.APPOINTMENT_CREATED, "appointment", entity.id
                )
                result = AppointmentView.model_validate(entity)
                tx.outbox.appointment(
                    EventType.APPOINTMENT_CREATED, await self._for_calendar(tx, entity)
                )
                # Booked again: a waiting "time for your next visit" text is not needed.
                if patient.phone:
                    await tx.messages.cancel_recalls_to(patient.phone)
                # A repeat is told about with the first one; its reminder still goes.
                await queue_appointment_messages(tx, entity, "booked", notice=series_id is None)
                return tx.idempotency.save(result)
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise SlotUnavailableError() from None
            raise

    async def get(self, context: RequestContext, appointment_id: UUID) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_READ)
        async with self._uow.transaction(context) as tx:
            entity = await self._get(tx, appointment_id)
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
        """The same visit again every few weeks at the same time of day, with the same
        doctor and type. A time that is taken is left out and listed; the rest are booked.
        For the front desk: a caller books one visit at a time."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        async with self._uow.transaction(context) as tx:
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
            starts_at = (local + timedelta(weeks=step * command.every_weeks)).astimezone(UTC)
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
            except (SlotUnavailableError, PastTimeError, NotThisDoctorError):
                skipped.append(starts_at)
        return RepeatResult(booked=booked, skipped=skipped)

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
            if first.series_id is None:
                rows = [first]
            else:
                rows = [
                    row
                    for row in await tx.appointments.in_series(first.series_id)
                    if row.status == "booked" and row.starts_at >= first.starts_at
                ]
        cancelled: list[AppointmentView] = []
        for index, row in enumerate(rows):
            version = command.expected_version if row.id == first.id else row.version
            cancelled.append(
                await self.cancel(
                    context,
                    row.id,
                    CancelAppointment(expected_version=version),
                    notice=index == 0,
                )
            )
        return cancelled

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
            entity.status = "cancelled"
            entity.version += 1
            await tx.appointments.flush()
            AuditService(tx.audit).record(
                context, AuditAction.APPOINTMENT_CANCELLED, "appointment", entity.id
            )
            result = AppointmentView.model_validate(entity)
            tx.outbox.appointment(
                EventType.APPOINTMENT_CANCELLED, await self._for_calendar(tx, entity)
            )
            await queue_appointment_messages(tx, entity, "cancelled", notice=notice)
            # Its time goes to those waiting for one, by text (app/appointments/waitlist).
            timezone = (
                await tx.schedule.timezone(entity.provider_id)
                or (await tx.schedule.settings()).clinic.timezone
            )
            await offer_freed_time(
                tx.appointments.session, tx.messages, context.tenant_id, entity, timezone
            )
            return tx.idempotency.save(result)

    async def reschedule(
        self,
        context: RequestContext,
        appointment_id: UUID,
        command: RescheduleAppointment,
        idempotency_key: str | None = None,
    ) -> AppointmentView:
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if command.starts_at > datetime.now(UTC) and self._calendar is not None:
            # The calendar is asked before the change is made, outside its transaction.
            async with self._uow.transaction(context) as tx:
                current = await self._get(tx, appointment_id)
            await self._check_calendar_now(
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
                if command.starts_at <= datetime.now(UTC):
                    raise PastTimeError()
                entity = await self._get(tx, appointment_id, lock=True)
                self._require_mutable(entity, command.expected_version)
                await self._require_notice(context, tx, entity, rescheduling=True)
                end = await self._end(
                    context, tx, entity.provider_id, entity.service_id, command.starts_at
                )
                if entity.starts_at == command.starts_at and entity.ends_at == end:
                    return tx.idempotency.save(AppointmentView.model_validate(entity))
                entity.starts_at, entity.ends_at = command.starts_at, end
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
                return tx.idempotency.save(result)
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
    ) -> datetime:
        """When an appointment starting here ends, once the schedule and rules allow it."""
        settings = await tx.schedule.settings()
        calendar = await tx.schedule.calendar(provider_id, settings)
        if calendar is None:
            raise SlotUnavailableError()
        earliest, latest = booking_window(context, settings, datetime.now(UTC))
        if starts_at < earliest or (latest is not None and starts_at > latest):
            raise SlotUnavailableError()
        ends_at = calendar.require_bookable(
            starts_at, await appointment_minutes(tx, settings, service_id, provider_id)
        )
        if await tx.schedule.calendar_busy(provider_id, starts_at, ends_at):
            raise SlotUnavailableError()
        return ends_at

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
        if (await tx.schedule.settings()).privacy.calendar_shows_patient_name:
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
        rules = (await tx.schedule.settings()).scheduling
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

    async def walk_in(self, context: RequestContext, command: WalkIn) -> AppointmentView:
        """The doctor's next free time today, booked and marked arrived at once."""
        require_permission(context, Permission.APPOINTMENT_WRITE)
        if context.actor_type == ActorType.CALLER:
            raise AuthorizationError()
        now = datetime.now(UTC)
        async with self._uow.transaction(context) as tx:
            timezone = await tx.schedule.timezone(command.provider_id) or (
                (await tx.schedule.settings()).clinic.timezone
            )
        local = now.astimezone(ZoneInfo(timezone))
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        slots = await AvailabilityService(self._uow).slots(
            context,
            command.provider_id,
            SlotQuery(starts_at=now + timedelta(minutes=1), ends_at=midnight.astimezone(UTC)),
            command.service_id,
        )
        if not slots:
            raise SlotUnavailableError()
        booked = await self.book(
            context,
            BookAppointment(
                provider_id=command.provider_id,
                patient_id=command.patient_id,
                service_id=command.service_id,
                starts_at=slots[0].starts_at,
                reason=None,
            ),
            f"walk-in:{command.patient_id}:{int(slots[0].starts_at.timestamp())}",
        )
        async with self._uow.transaction(context) as tx:
            entity = await self._get(tx, booked.id, lock=True)
            entity.arrived_at = now
            entity.version += 1
            await tx.appointments.flush()
            AuditService(tx.audit).record(
                context, AuditAction.APPOINTMENT_WALK_IN, "appointment", entity.id
            )
            return (await self._views(context, tx, [entity]))[0]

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
            if outcome == "booked":
                if entity.status not in {"completed", "no_show"} and entity.arrived_at is None:
                    raise AppointmentStateError()
                entity.status, entity.outcome_at, entity.arrived_at = "booked", None, None
                action = AuditAction.APPOINTMENT_OUTCOME_UNDONE
                # A recall queued by the mark goes with it.
                await tx.messages.cancel_for_appointment(entity.id)
            elif entity.status != "booked":
                raise AppointmentStateError()
            elif outcome == "arrived":
                if not entity.starts_at - ARRIVE_EARLY <= now <= entity.ends_at + ARRIVE_LATE:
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
            await tx.appointments.flush()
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
