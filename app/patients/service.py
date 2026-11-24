from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ai.caller_check import names_match
from app.appointments.models import Appointment
from app.appointments.waitlist import WaitlistEntry
from app.audit.events import AuditAction
from app.audit.service import AuditService
from app.auth.context import RequestContext
from app.auth.policies import Permission, require_permission
from app.calls.models import Call
from app.core.database.search import contains
from app.core.database.unit_of_work import Transaction, UnitOfWork
from app.core.errors import ConflictError, NotFoundError, ValidationFailedError
from app.messaging.models import Conversation
from app.patients.models import Patient
from app.patients.schemas import (
    CreatePatient,
    LikelyDuplicate,
    MergePatients,
    PatientView,
    UpdatePatient,
    UpdatePatientVerification,
)
from app.tickets.models import Ticket


class PatientService:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def create(self, context: RequestContext, command: CreatePatient) -> PatientView:
        require_permission(context, Permission.PATIENT_WRITE)
        try:
            async with self._uow.transaction(context) as tx:
                entity = await tx.patients.add(
                    Patient(tenant_id=context.tenant_id, **command.model_dump())
                )
                AuditService(tx.audit).record(
                    context, AuditAction.PATIENT_CREATED, "patient", entity.id
                )
                return (await _views(tx, [entity]))[0]
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise ConflictError() from None
            raise

    async def get(self, context: RequestContext, patient_id: UUID) -> PatientView:
        require_permission(context, Permission.PATIENT_READ)
        async with self._uow.transaction(context) as tx:
            entity = await tx.patients.get(patient_id)
            if entity is None:
                raise NotFoundError()
            AuditService(tx.audit).record(context, AuditAction.PATIENT_VIEWED, "patient", entity.id)
            return (await _views(tx, [entity]))[0]

    async def update(
        self, context: RequestContext, patient_id: UUID, command: UpdatePatient
    ) -> PatientView:
        require_permission(context, Permission.PATIENT_WRITE)
        async with self._uow.transaction(context) as tx:
            entity = await tx.patients.get(patient_id, lock=True)
            if entity is None:
                raise NotFoundError()
            previous_phone = entity.phone
            for field, value in command.model_dump().items():
                setattr(entity, field, value)
            await tx.patients.flush()
            if command.sms_opt_out:
                # Texts already waiting, such as a reminder, must not go out either.
                await tx.messages.cancel_texts_to(previous_phone)
            AuditService(tx.audit).record(
                context, AuditAction.PATIENT_UPDATED, "patient", entity.id
            )
            return (await _views(tx, [entity]))[0]

    async def set_verification(
        self, context: RequestContext, patient_id: UUID, command: UpdatePatientVerification
    ) -> PatientView:
        require_permission(context, Permission.PATIENT_WRITE)
        try:
            async with self._uow.transaction(context) as tx:
                entity = await tx.patients.get(patient_id, lock=True)
                if entity is None:
                    raise NotFoundError()
                entity.date_of_birth = command.date_of_birth
                entity.account_identifier = command.account_identifier
                await tx.patients.flush()
                await tx.patients.revoke_call_access(patient_id)
                AuditService(tx.audit).record(
                    context, AuditAction.PATIENT_VERIFICATION_UPDATED, "patient", entity.id
                )
                return (await _views(tx, [entity]))[0]
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise ConflictError() from None
            raise

    async def list(
        self, context: RequestContext, limit: int, offset: int, q: str | None = None
    ) -> list[PatientView]:
        require_permission(context, Permission.PATIENT_READ)
        async with self._uow.transaction(context) as tx:
            entities = await tx.patients.list(
                limit,
                offset,
                Patient.merged_into_id.is_(None),
                contains(q, Patient.display_name, Patient.phone),
            )
            AuditService(tx.audit).record(context, AuditAction.PATIENTS_VIEWED, "patients")
            return await _views(tx, entities)

    async def duplicates(self, context: RequestContext) -> Sequence[LikelyDuplicate]:
        """Pairs that are probably one person: the same number and a matching name, or
        the same name and date of birth. A family member booked under someone else's
        number is not their duplicate."""
        require_permission(context, Permission.PATIENT_READ)
        async with self._uow.transaction(context) as tx:
            rows = (
                await tx.patients.session.scalars(
                    select(Patient)
                    .where(
                        Patient.tenant_id == context.tenant_id,
                        Patient.merged_into_id.is_(None),
                    )
                    .order_by(Patient.created_at)
                    .limit(MAX_SCANNED)
                )
            ).all()
            pairs: list[tuple[Patient, Patient, str]] = []
            seen: set[tuple[UUID, UUID]] = set()

            def add(first: Patient, second: Patient, reason: str) -> None:
                key = (first.id, second.id)
                if key not in seen and len(pairs) < MAX_PAIRS:
                    seen.add(key)
                    pairs.append((first, second, reason))

            for index, first in enumerate(rows):
                for second in rows[index + 1 :]:
                    family = first.id in (second.contact_patient_id,) or second.id in (
                        first.contact_patient_id,
                    )
                    if family:
                        continue
                    same_name = names_match(first.display_name, second.display_name) or (
                        names_match(second.display_name, first.display_name)
                    )
                    if not same_name:
                        continue
                    if first.phone == second.phone:
                        add(first, second, "same_phone")
                    elif first.date_of_birth and first.date_of_birth == second.date_of_birth:
                        add(first, second, "same_birth")
            views = {
                view.id: view
                for view in await _views(tx, [row for pair in pairs for row in pair[:2]])
            }
            AuditService(tx.audit).record(context, AuditAction.PATIENTS_VIEWED, "patients")
            return [
                LikelyDuplicate(
                    patients=[views[first.id], views[second.id]],
                    reason=reason,  # pyright: ignore[reportArgumentType]
                )
                for first, second, reason in pairs
            ]

    async def merge(
        self, context: RequestContext, keep_id: UUID, command: MergePatients
    ) -> PatientView:
        """Everything of the duplicate moves to the kept patient: visits, calls, texts,
        tickets, waiting-list places and family booked under them. Details the kept one
        lacks are taken from it; a "no texts" from either stands. The duplicate stays
        on file, marked as merged."""
        require_permission(context, Permission.PATIENT_WRITE)
        if command.duplicate_id == keep_id:
            raise ValidationFailedError([("duplicate_id", "Choose another patient.")])
        try:
            async with self._uow.transaction(context) as tx:
                keep = await tx.patients.get(keep_id, lock=True)
                duplicate = await tx.patients.get(command.duplicate_id, lock=True)
                if keep is None or duplicate is None:
                    raise NotFoundError()
                if keep.merged_into_id is not None or duplicate.merged_into_id is not None:
                    raise ConflictError()
                old, new = duplicate.id, keep.id
                session = tx.patients.session
                tenant = Patient.tenant_id == context.tenant_id
                for model in (Appointment, Conversation, Ticket, WaitlistEntry):
                    await session.execute(
                        update(model)
                        .where(model.tenant_id == context.tenant_id, model.patient_id == old)
                        .values(patient_id=new)
                    )
                for column in ("access_patient_id", "verified_patient_id"):
                    await session.execute(
                        update(Call)
                        .where(Call.tenant_id == context.tenant_id, getattr(Call, column) == old)
                        .values({column: new})
                    )
                await session.execute(
                    update(Patient)
                    .where(tenant, Patient.contact_patient_id == old, Patient.id != new)
                    .values(contact_patient_id=new)
                )
                if keep.contact_patient_id == old:
                    # The kept one was booked under the duplicate: it stands on its own now.
                    keep.contact_patient_id = duplicate.contact_patient_id
                for field in ("date_of_birth", "email", "language"):
                    if getattr(keep, field) is None and getattr(duplicate, field) is not None:
                        setattr(keep, field, getattr(duplicate, field))
                if keep.account_identifier is None and duplicate.account_identifier:
                    keep.account_identifier, duplicate.account_identifier = (
                        duplicate.account_identifier,
                        None,
                    )
                    await tx.patients.flush()
                keep.sms_opt_out = keep.sms_opt_out or duplicate.sms_opt_out
                duplicate.merged_into_id = new
                duplicate.contact_patient_id = None
                await tx.patients.flush()
                AuditService(tx.audit).record(context, AuditAction.PATIENT_MERGED, "patient", new)
                return (await _views(tx, [keep]))[0]
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                # Both had a visit at the same time: one of them is cancelled first.
                raise OverlappingVisitsError() from None
            raise


class OverlappingVisitsError(ConflictError):
    code = "overlapping_visits"
    public_message = "Both patients have a visit at the same time. Cancel one of them, then merge."


# Patients looked through for duplicates, and pairs listed at most.
MAX_SCANNED = 3000
MAX_PAIRS = 50


async def _views(tx: Transaction, entities: Sequence[Patient]) -> list[PatientView]:
    """Patient views, with the name of whoever booked a family member in."""
    contacts = await tx.patients.contacts(
        {row.id for row in entities if row.contact_patient_id is not None}
    )
    return [
        PatientView.model_validate(row).model_copy(update={"contact_name": contacts.get(row.id)})
        for row in entities
    ]
