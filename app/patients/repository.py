from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.context import RequestContext
from app.calls.models import Call
from app.core.database.domain import ScopedRepository
from app.patients.models import Patient


class PatientRepository(ScopedRepository[Patient]):
    def __init__(self, session: AsyncSession, context: RequestContext) -> None:
        super().__init__(Patient, session, context)

    @property
    def session(self) -> AsyncSession:
        """For moving a merged patient's records, across tables, in this transaction."""
        return self._session

    async def display_names(self, ids: set[UUID]) -> dict[UUID, str]:
        if not ids:
            return {}
        rows = await self._session.execute(
            select(Patient.id, Patient.display_name).where(
                Patient.tenant_id == self._context.tenant_id, Patient.id.in_(ids)
            )
        )
        return {row[0]: row[1] for row in rows}

    async def contacts(self, ids: set[UUID]) -> dict[UUID, str]:
        """Who booked each of these patients in, for family members booked by another
        patient: patient id to that patient's name."""
        if not ids:
            return {}
        contact = aliased(Patient)
        rows = await self._session.execute(
            select(Patient.id, contact.display_name)
            .join(
                contact,
                (contact.tenant_id == Patient.tenant_id)
                & (contact.id == Patient.contact_patient_id),
            )
            .where(Patient.tenant_id == self._context.tenant_id, Patient.id.in_(ids))
        )
        return {row[0]: row[1] for row in rows}

    async def revoke_call_access(self, patient_id: UUID) -> None:
        await self._session.execute(
            update(Call)
            .where(
                Call.tenant_id == self._context.tenant_id,
                Call.status == "active",
                or_(
                    Call.access_patient_id == patient_id,
                    Call.verified_patient_id == patient_id,
                ),
            )
            .values(
                access_patient_id=None,
                verified_patient_id=None,
                access_digest=None,
                access_salt=None,
                access_expires_at=None,
                verification_expires_at=None,
                access_attempts=0,
            )
        )
