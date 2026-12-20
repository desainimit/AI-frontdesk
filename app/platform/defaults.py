"""What every new clinic starts with, editable by a platform administrator.

Until an administrator saves their own version, the product's built-in defaults apply
(`app.settings.defaults`). Changing the defaults affects clinics created afterwards;
existing clinics keep their own settings.
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent, PlatformSettings
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.settings.defaults import DEFAULT_SERVICES, default_settings
from app.settings.industries import SALON_TEMPLATES, BusinessType
from app.settings.schemas import (
    CallSettings,
    ClinicConfiguration,
    ClinicSettings,
    HoursSettings,
    NotificationSettings,
    PrivacySettings,
    ReceptionistSettings,
    SchedulingSettings,
    TicketSettings,
)

# Written where the clinic's own name belongs; filled in when a clinic is created.
CLINIC_NAME = "{{clinic_name}}"


class DefaultService(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    minutes: int = Field(ge=5, le=240, multiple_of=5)


class WorkspaceDefaults(BaseModel):
    """A new clinic's settings, minus the details that are its own (name, address)."""

    model_config = ConfigDict(extra="forbid")
    business_type: BusinessType = BusinessType.CLINIC
    hours: HoursSettings
    receptionist: ReceptionistSettings
    calls: CallSettings
    scheduling: SchedulingSettings
    notifications: NotificationSettings
    privacy: PrivacySettings
    tickets: TicketSettings
    services: list[DefaultService] = Field(min_length=1, max_length=20)

    @field_validator("scheduling")
    @classmethod
    def portable_rules(cls, rules: SchedulingSettings) -> SchedulingSettings:
        if rules.overrides or rules.resources or rules.packs or rules.requirements:
            raise ValueError("Assign locations, services and staff in the individual workspace")
        return rules

    @field_validator("services")
    @classmethod
    def unique_names(cls, values: list[DefaultService]) -> list[DefaultService]:
        if len({item.name.lower() for item in values}) != len(values):
            raise ValueError("Each appointment type needs its own name")
        return values

    def settings_for(
        self, clinic_name: str, timezone: str, business_type: BusinessType = BusinessType.CLINIC
    ) -> ClinicConfiguration:
        receptionist = self.receptionist.model_copy(
            update={
                field: getattr(self.receptionist, field).replace(CLINIC_NAME, clinic_name)
                for field in ("greeting", "instructions", "unknown_answer")
            }
        )
        if business_type != BusinessType.CLINIC and timezone.startswith("Europe/"):
            receptionist.disclose_ai = True
        return ClinicConfiguration(
            business_type=business_type,
            clinic=ClinicSettings(name=clinic_name, timezone=timezone),
            hours=self.hours,
            receptionist=receptionist,
            calls=self.calls,
            scheduling=self.scheduling,
            notifications=self.notifications,
            privacy=self.privacy,
            tickets=self.tickets,
        )


def product_defaults(business_type: BusinessType = BusinessType.CLINIC) -> WorkspaceDefaults:
    """The defaults the product ships with."""
    document = default_settings(CLINIC_NAME)
    services = [DefaultService(name=name, minutes=minutes) for name, minutes in DEFAULT_SERVICES]
    if business_type == BusinessType.MED_SPA:
        services = [
            DefaultService(
                name="Consultation",
                minutes=30,
                description="Time to discuss your questions with a practitioner.",
            )
        ]
        document.hours.windows = []
        document.receptionist.instructions = (
            "Help clients book consultations and answer administrative questions from our "
            "published information. For a prospective client, offer to take a message for "
            "the team. Ask only for the contact details needed for the callback."
        )
        document.tickets.categories = [
            "Consultation request",
            "Treatment inquiry",
            "Pricing question",
            "Practitioner callback",
            "Follow-up",
            "Other",
        ]
    elif template := SALON_TEMPLATES.get(business_type):
        services = [
            DefaultService(name=name, minutes=minutes) for _, name, minutes in template.services
        ]
        document.hours.windows = []
        document.receptionist.instructions = (
            f"{template.booking_questions}\n\n"
            "If you cannot complete a booking, ask for the client's name and best callback "
            "number only if you do not already have them. Note the request and preferred time."
        )
        document.tickets.categories = [
            "Booking request",
            "Service inquiry",
            "Pricing question",
            "Waitlist inquiry",
            "Callback request",
            "Other",
        ]
    return WorkspaceDefaults(
        business_type=business_type,
        **document.model_dump(exclude={"clinic", "business_type"}),
        services=services,
    )


async def load_defaults(session: AsyncSession) -> WorkspaceDefaults:
    """The administrators' saved defaults, or the product's. Needs the platform scope."""
    row = await session.get(PlatformSettings, 1)
    if row is None or row.workspace_defaults is None:
        return product_defaults()
    return WorkspaceDefaults.model_validate(row.workspace_defaults)


class DefaultsView(BaseModel):
    defaults: WorkspaceDefaults
    # False while the product's own defaults are in use.
    customised: bool


class WorkspaceDefaultsService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, context: PlatformContext) -> DefaultsView:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            row = await session.get(PlatformSettings, 1)
            return DefaultsView(
                defaults=await load_defaults(session),
                customised=row is not None and row.workspace_defaults is not None,
            )

    async def save(
        self, context: PlatformContext, command: WorkspaceDefaults | None
    ) -> DefaultsView:
        """Save new defaults, or with None go back to the product's."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            row = await session.get(PlatformSettings, 1, with_for_update=True)
            if row is None:
                raise RuntimeError("platform_settings has no row; run the setup job")
            if command and command.business_type != BusinessType.CLINIC:
                raise ConflictError()
            row.workspace_defaults = command.model_dump(mode="json") if command else None
            session.add(
                PlatformAuditEvent(
                    user_id=context.user_id,
                    request_id=context.request_id,
                    action="workspace_defaults_saved" if command else "workspace_defaults_reset",
                )
            )
            await session.flush()
            return DefaultsView(
                defaults=command or product_defaults(), customised=command is not None
            )
