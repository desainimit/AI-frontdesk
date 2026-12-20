"""The clinic's doctors, services and locations, read once when a call starts.

Two uses: speech recognition is told the names so it hears them right ("Dr. Mehta"
heard as "doctor matter"), and the model is given the list with ids so it can check a
doctor's diary at once instead of first looking up who works there.

Recognition is also told the names of the patients this caller is likely to be: those
on the calling number, and those with an appointment soon (who call to move it). Those
names go to speech recognition only, never to the model.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.romanize import latin_fold
from app.appointments.models import Appointment
from app.clinic.models import Service
from app.core.database.rls import set_tenant_scope
from app.locations.models import Location
from app.patients.models import Patient
from app.providers.models import Provider
from app.settings.industries import SALON_TEMPLATES
from app.settings.schemas import ClinicConfiguration

logger = logging.getLogger(__name__)

MAX_TERMS = 100
MAX_TERM_LENGTH = 60
MAX_LISTED = 40
# Patients with an appointment in this window are the likeliest callers.
EXPECTED_FROM = timedelta(hours=2)
EXPECTED_UNTIL = timedelta(days=3)
MAX_EXPECTED = 40


@dataclass(frozen=True)
class KnownCaller:
    first_name: str
    language: str | None


@dataclass(frozen=True)
class ClinicDirectory:
    clinic: str
    providers: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    services: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    locations: list[str] = field(default_factory=list[str])
    # For recognition only: the caller's own names on file, then others expected soon.
    callers: list[str] = field(default_factory=list[str])
    expected: list[str] = field(default_factory=list[str])
    # The one patient this number belongs to, read with the rest so the greeting can
    # say their name without a lookup of its own; None for a shared or unknown number.
    known: KnownCaller | None = None

    @property
    def keyterms(self) -> tuple[str, ...]:
        """Names a caller is likely to say, for speech recognition."""
        # Most important first: the list is cut at MAX_TERMS.
        names = [
            self.clinic,
            *spellings(self.callers),
            *(str(item["name"]) for item in self.providers),
            *(str(item["name"]) for item in self.services),
            *self.locations,
            *spellings(self.expected),
        ]
        clean = (" ".join(name.split()) for name in names if name)
        unique = dict.fromkeys(name for name in clean if 1 < len(name) <= MAX_TERM_LENGTH)
        return tuple(unique)[:MAX_TERMS]

    @property
    def for_model(self) -> dict[str, Any]:
        """Doctors and services with their ids, so the model can book without a lookup.
        A clinic with several locations has them listed too, and each doctor's own."""
        listed: dict[str, Any] = {"doctors": self.providers, "services": self.services}
        if len(self.locations) > 1:
            listed["locations"] = self.locations
        return listed


def spellings(names: list[str]) -> list[str]:
    """Each name as stored and, for one in Hindi or Gujarati script, in Latin letters:
    the caller may be transcribed in either ("निमित देसाई", "Nimit Desai")."""
    out: list[str] = []
    for name in names:
        out.append(name)
        latin = latin_fold(name)
        if latin != name.casefold() and latin.isascii():
            out.append(latin.title())
    return out


async def expected_callers(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, caller_number: str | None
) -> tuple[list[str], list[str], KnownCaller | None]:
    """The names on the calling number, those of patients with an appointment soon, and
    the one patient the number belongs to (as recognition of the caller decides it)."""
    try:
        async with sessions.begin() as session:
            await set_tenant_scope(session, tenant_id)
            on_number: list[tuple[str, str | None, UUID | None]] = []
            if caller_number:
                rows = await session.execute(
                    select(Patient.display_name, Patient.language, Patient.contact_patient_id)
                    .where(
                        Patient.tenant_id == tenant_id,
                        Patient.phone == caller_number,
                        Patient.merged_into_id.is_(None),
                    )
                    .limit(5)
                )
                on_number = [(name, spoken, contact) for name, spoken, contact in rows.tuples()]
            callers = [name for name, _, _ in on_number]
            # A child or parent booked under this number is not the caller.
            own = [(name, spoken) for name, spoken, contact in on_number if contact is None]
            words = own[0][0].split() if len(own) == 1 else []
            known = KnownCaller(words[0], own[0][1]) if words else None
            now = datetime.now(UTC)
            expected = await session.scalars(
                select(Patient.display_name)
                .join(
                    Appointment,
                    (Appointment.tenant_id == Patient.tenant_id)
                    & (Appointment.patient_id == Patient.id),
                )
                .where(
                    Patient.tenant_id == tenant_id,
                    Appointment.status == "booked",
                    Appointment.starts_at >= now - EXPECTED_FROM,
                    Appointment.starts_at <= now + EXPECTED_UNTIL,
                )
                .order_by(Appointment.starts_at)
                .limit(MAX_EXPECTED)
            )
            return callers, list(dict.fromkeys(expected)), known
    except Exception:
        # Optional: recognition still works, only less well on names.
        logger.warning("expected_callers_unavailable", extra={"tenant_id": str(tenant_id)})
        return [], [], None


async def clinic_directory(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    configuration: ClinicConfiguration,
    caller_number: str | None = None,
) -> ClinicDirectory:
    callers, expected, known = await expected_callers(sessions, tenant_id, caller_number)
    try:
        async with sessions.begin() as session:
            await set_tenant_scope(session, tenant_id)
            providers = await session.execute(
                select(
                    Provider.id,
                    Provider.display_name,
                    Provider.specialty,
                    Location.name,
                    Location.id,
                )
                .join(
                    Location,
                    (Location.tenant_id == Provider.tenant_id)
                    & (Location.id == Provider.location_id),
                )
                .where(Provider.tenant_id == tenant_id, Provider.is_active.is_(True))
                .order_by(Provider.display_name)
                .limit(MAX_LISTED)
            )
            services = await session.scalars(
                select(Service)
                .where(Service.tenant_id == tenant_id, Service.is_active.is_(True))
                .order_by(Service.name)
                .limit(MAX_LISTED)
            )
            locations = list(
                await session.scalars(
                    select(Location.name).where(Location.tenant_id == tenant_id).limit(10)
                )
            )
            # Where each doctor works, when there is more than one place: the caller
            # hears it with the times, without a lookup of its own.
            several = len(locations) > 1
            overrides = {rule.target_id: rule for rule in configuration.scheduling.overrides}

            def guidance(*targets: UUID) -> dict[str, Any]:
                details: dict[str, Any] = {}
                for target in targets:
                    rule = overrides.get(target)
                    if not rule:
                        continue
                    if rule.staff_only:
                        details["staff_booking_only"] = True
                    if rule.booking_question:
                        details["booking_question"] = rule.booking_question
                    if rule.class_capacity:
                        details["shared_class"] = True
                return details

            return ClinicDirectory(
                configuration.clinic.name,
                [
                    {
                        "id": str(row[0]),
                        "name": row[1],
                        "specialty": row[2] or "",
                        **guidance(row[4], row[0]),
                        **({"location": row[3]} if several else {}),
                    }
                    for row in providers
                ],
                [
                    {
                        "id": str(row.id),
                        "name": row.name,
                        "minutes": row.duration_minutes,
                        **row.public_details(),
                        **guidance(row.id),
                        **(
                            {"description": row.description[:300]}
                            if row.description and configuration.business_type in SALON_TEMPLATES
                            else {}
                        ),
                        # Only these doctors do it; without it, any doctor does.
                        **(
                            {"only_doctor_ids": [str(id) for id in row.provider_ids]}
                            if row.provider_ids
                            else {}
                        ),
                    }
                    for row in services
                ],
                locations,
                callers,
                expected,
                known,
            )
    except Exception:
        # Optional: the model can still look them up, and recognition still works,
        # only less well on names.
        logger.warning("clinic_directory_unavailable", extra={"tenant_id": str(tenant_id)})
        return ClinicDirectory(
            configuration.clinic.name, callers=callers, expected=expected, known=known
        )
