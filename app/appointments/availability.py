from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.appointments.commands import SlotQuery
from app.appointments.errors import NotThisDoctorError
from app.appointments.schemas import Slot
from app.appointments.slots import available_slots
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import Transaction, UnitOfWork
from app.core.errors import NotFoundError
from app.settings.schemas import ClinicConfiguration


async def appointment_minutes(
    tx: Transaction,
    settings: ClinicConfiguration,
    service_id: UUID | None,
    provider_id: UUID | None = None,
) -> int:
    """Time reserved for a service and its buffer; the clinic's usual length without one.
    A type only some doctors do is refused for anyone else."""
    if service_id is None:
        return settings.scheduling.default_appointment_minutes
    service = await tx.schedule.service(service_id)
    if service is None or not service.is_active:
        raise NotFoundError()
    if provider_id is not None and service.provider_ids and provider_id not in service.provider_ids:
        raise NotThisDoctorError()
    return service.duration_minutes + service.buffer_minutes


def booking_window(
    context: RequestContext, settings: ClinicConfiguration, now: datetime
) -> tuple[datetime, datetime | None]:
    """Earliest and latest start a booking may have.

    The clinic's notice and how-far-ahead rules are for patients booking through the
    receptionist. Staff may book any future time.
    """
    if context.actor_type != ActorType.CALLER:
        return now, None
    rules = settings.scheduling
    return (
        now + timedelta(minutes=rules.minimum_notice_minutes),
        now + timedelta(days=rules.booking_horizon_days),
    )


class AvailabilityService:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def slots(
        self,
        context: RequestContext,
        provider_id: UUID,
        query: SlotQuery,
        service_id: UUID | None = None,
    ) -> list[Slot]:
        require_permission(context, Permission.DIRECTORY_READ)
        async with self._uow.transaction(context) as tx:
            found = await self._slots(context, tx, provider_id, query, service_id)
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
    ) -> list[Slot] | None:
        settings = await tx.schedule.settings()
        calendar = await tx.schedule.calendar(provider_id, settings)
        if calendar is None:
            return None
        minutes = await appointment_minutes(tx, settings, service_id, provider_id)
        earliest, latest = booking_window(context, settings, datetime.now(UTC))
        starts_at = max(query.starts_at, earliest)
        ends_at = min(query.ends_at, latest) if latest else query.ends_at
        if ends_at <= starts_at:
            return []
        occupied = await tx.appointments.between(provider_id, starts_at, ends_at)
        # Booked here, or taken in the provider's own calendar.
        busy = sorted(
            [(row.starts_at, row.ends_at) for row in occupied]
            + await tx.schedule.calendar_busy(provider_id, starts_at, ends_at)
        )
        return available_slots(
            calendar,
            busy,
            starts_at=starts_at,
            ends_at=ends_at,
            minutes=minutes,
        )
