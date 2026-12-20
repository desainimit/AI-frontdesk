from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, false, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.commands import RelatedScope
from app.appointments.models import Appointment, AppointmentCounter
from app.auth.context import ActorType, RequestContext
from app.core.database.domain import ScopedRepository
from app.core.errors import ConflictError
from app.patients.models import Patient


class AppointmentRepository(ScopedRepository[Appointment]):
    def __init__(self, session: AsyncSession, context: RequestContext) -> None:
        super().__init__(Appointment, session, context)

    @property
    def session(self) -> AsyncSession:
        """For work that goes with an appointment change in the same transaction."""
        return self._session

    def _callers(self) -> ColumnElement[bool]:
        """A caller's own appointments and those of family members they booked for."""
        patient = self._context.patient_id
        if patient is None:
            return false()
        family = select(Patient.id).where(
            Patient.tenant_id == self._context.tenant_id, Patient.contact_patient_id == patient
        )
        return or_(Appointment.patient_id == patient, Appointment.patient_id.in_(family))

    async def get(self, identity: UUID, *, lock: bool = False) -> Appointment | None:
        query = select(Appointment).where(
            Appointment.tenant_id == self._context.tenant_id, Appointment.id == identity
        )
        if self._context.actor_type == ActorType.CALLER:
            query = query.where(self._callers())
        return await self._session.scalar(query.with_for_update() if lock else query)

    async def next_number(self) -> int:
        """The clinic's next appointment number. Taken in the booking's own transaction,
        so a booking that fails gives its number back."""
        statement = (
            insert(AppointmentCounter)
            .values(tenant_id=self._context.tenant_id, last=1)
            .on_conflict_do_update(
                index_elements=[AppointmentCounter.tenant_id],
                set_={"last": AppointmentCounter.last + 1},
            )
            .returning(AppointmentCounter.last)
        )
        return int(await self._session.scalar(statement) or 1)

    async def search(
        self,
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
    ) -> Sequence[Appointment]:
        query = select(Appointment).where(Appointment.tenant_id == self._context.tenant_id)
        if self._context.actor_type == ActorType.CALLER:
            query = query.where(self._callers())
        if isinstance(status, tuple):
            query = query.where(Appointment.status.in_(status))
        elif status is not None:
            query = query.where(Appointment.status == status)
        if provider_id is not None:
            query = query.where(Appointment.provider_id == provider_id)
        if patient_id is not None:
            query = query.where(Appointment.patient_id == patient_id)
        if starts_from is not None:
            query = query.where(Appointment.starts_at >= starts_from)
        if starts_to is not None:
            query = query.where(Appointment.starts_at <= starts_to)
        if number is not None:
            query = query.where(Appointment.number == number)
        order = Appointment.starts_at.desc() if newest_first else Appointment.starts_at
        return (
            await self._session.scalars(
                query.order_by(order, Appointment.id).limit(limit).offset(offset)
            )
        ).all()

    async def related(
        self, anchor: Appointment, scope: RelatedScope, *, lock: bool = False
    ) -> Sequence[Appointment]:
        column = {
            "group": Appointment.group_id,
            "class": Appointment.class_id,
            "series": Appointment.series_id,
        }[scope]
        key = getattr(anchor, column.key)
        if key is None or self._context.actor_type == ActorType.CALLER:
            return []
        query = (
            select(Appointment)
            .where(
                Appointment.tenant_id == self._context.tenant_id,
                column == key,
                Appointment.status == "booked",
                Appointment.starts_at > datetime.now(UTC),
            )
            .order_by(Appointment.starts_at, Appointment.id)
            .limit(105)
        )
        if lock:
            # An already loaded anchor can have changed while waiting for the lock.
            query = query.with_for_update().execution_options(populate_existing=True)
        rows = (await self._session.scalars(query)).all()
        if len(rows) >= 105:
            # Never present a truncated series as "all upcoming".
            raise ConflictError()
        return rows

    async def between(
        self, provider_id: UUID, start: datetime, end: datetime
    ) -> Sequence[Appointment]:
        return (
            await self._session.scalars(
                select(Appointment)
                .where(
                    Appointment.tenant_id == self._context.tenant_id,
                    Appointment.provider_id == provider_id,
                    Appointment.status == "booked",
                    Appointment.starts_at < end,
                    Appointment.ends_at > start,
                )
                .order_by(Appointment.starts_at)
            )
        ).all()
