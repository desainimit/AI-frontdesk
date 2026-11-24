"""Today's waiting room: who has arrived and not yet been seen, per doctor, and how far
behind each doctor is running. Read by the front desk's queue screen and by a caller
asking how long the wait is (who gets counts only, never names)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select

from app.appointments.models import Appointment
from app.core.database.unit_of_work import Transaction

# How much of the day around now the queue covers.
EARLIER = timedelta(hours=12)
LATER = timedelta(hours=14)


@dataclass
class DoctorQueue:
    provider_id: UUID
    # Arrived and not yet seen, by appointment time.
    waiting: list[Appointment] = field(default_factory=list[Appointment])
    # Still to come today, not yet arrived.
    expected: list[Appointment] = field(default_factory=list[Appointment])

    def running_late(self, now: datetime) -> int:
        """Minutes behind: since the earliest waiting patient's time, when it has passed."""
        due = [row.starts_at for row in self.waiting if row.starts_at <= now]
        return max(0, int((now - min(due)).total_seconds() // 60)) if due else 0

    def ahead_of(self, appointment: Appointment) -> int:
        """Patients to be seen first: those waiting with an earlier time."""
        return sum(
            1
            for row in self.waiting
            if row.id != appointment.id and row.starts_at < appointment.starts_at
        )


async def todays_queues(
    tx: Transaction, tenant_id: UUID, now: datetime, provider_id: UUID | None = None
) -> dict[UUID, DoctorQueue]:
    """Booked appointments around today, grouped by doctor."""
    query = select(Appointment).where(
        Appointment.tenant_id == tenant_id,
        Appointment.status == "booked",
        Appointment.starts_at >= now - EARLIER,
        Appointment.starts_at < now + LATER,
    )
    if provider_id is not None:
        query = query.where(Appointment.provider_id == provider_id)
    rows: Sequence[Appointment] = (
        await tx.appointments.session.scalars(query.order_by(Appointment.starts_at))
    ).all()
    queues: dict[UUID, DoctorQueue] = {}
    for row in rows:
        queue = queues.setdefault(row.provider_id, DoctorQueue(row.provider_id))
        if row.arrived_at is not None:
            queue.waiting.append(row)
        elif row.ends_at > now:
            queue.expected.append(row)
    return queues


class WaitingPatient(BaseModel):
    appointment_id: UUID
    patient_id: UUID
    patient_name: str | None
    starts_at: datetime
    arrived_at: datetime
    waited_minutes: int


class QueueView(BaseModel):
    """One doctor's waiting room now."""

    provider_id: UUID
    provider_name: str
    running_late_minutes: int
    waiting: list[WaitingPatient]
    still_expected: int


def minutes_since(moment: datetime, now: datetime | None = None) -> int:
    return max(0, int(((now or datetime.now(UTC)) - moment).total_seconds() // 60))
