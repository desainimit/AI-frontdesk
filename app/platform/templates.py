"""Named starting settings for kinds of clinic, picked when a clinic is created.

The platform's defaults (app/platform/defaults.py) stay the general template; these
are extra ones such as "Dental clinic". Saving one affects clinics created afterwards;
existing clinics keep their own settings. Saved straight away, no draft step.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError
from app.identity.sessions import platform_scope
from app.platform.defaults import WorkspaceDefaults, load_defaults, product_defaults
from app.platform.models import ClinicTemplate, PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.settings.industries import BusinessType

MAX_TEMPLATES = 50


class TemplateSummary(BaseModel):
    business_type: BusinessType = BusinessType.CLINIC
    id: UUID
    name: str
    kind: str
    services: int
    updated_at: datetime


class TemplateView(TemplateSummary):
    defaults: WorkspaceDefaults


class NewTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="", max_length=40)
    # Copy this template; without one, start from the platform's defaults.
    copy_of: UUID | None = None
    business_type: BusinessType = BusinessType.CLINIC


class SaveTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="", max_length=40)
    defaults: WorkspaceDefaults


def _view(row: ClinicTemplate) -> TemplateView:
    defaults = WorkspaceDefaults.model_validate(row.defaults)
    return TemplateView(
        id=row.id,
        name=row.name,
        kind=row.kind,
        services=len(defaults.services),
        business_type=defaults.business_type,
        updated_at=row.updated_at,
        defaults=defaults,
    )


async def template_defaults(session: AsyncSession, template_id: UUID | None) -> WorkspaceDefaults:
    """What a new clinic starts with: the chosen template, or the platform's defaults."""
    if template_id is None:
        return await load_defaults(session)
    row = await session.get(ClinicTemplate, template_id)
    if row is None:
        raise NotFoundError()
    return WorkspaceDefaults.model_validate(row.defaults)


class PlatformTemplateService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def all(self, context: PlatformContext) -> list[TemplateSummary]:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            rows = await db.scalars(select(ClinicTemplate).order_by(ClinicTemplate.name))
            return [TemplateSummary(**_view(row).model_dump(exclude={"defaults"})) for row in rows]

    async def get(self, context: PlatformContext, template_id: UUID) -> TemplateView:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.get(ClinicTemplate, template_id)
            if row is None:
                raise NotFoundError()
            return _view(row)

    async def create(self, context: PlatformContext, command: NewTemplate) -> TemplateView:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        try:
            async with self._sessions.begin() as db:
                await platform_scope(db, context)
                count = len(list(await db.scalars(select(ClinicTemplate.id))))
                if count >= MAX_TEMPLATES:
                    raise ConflictError()
                defaults = (
                    await template_defaults(db, command.copy_of)
                    if command.copy_of or command.business_type == BusinessType.CLINIC
                    else product_defaults(command.business_type)
                )
                row = ClinicTemplate(
                    name=command.name, kind=command.kind, defaults=defaults.model_dump(mode="json")
                )
                db.add(row)
                await db.flush()
                _audit(db, context, "template_created", row.id)
                await db.refresh(row)
                return _view(row)
        except IntegrityError:
            # Another template already has this name.
            raise ConflictError() from None

    async def save(
        self, context: PlatformContext, template_id: UUID, command: SaveTemplate
    ) -> TemplateView:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        try:
            async with self._sessions.begin() as db:
                await platform_scope(db, context)
                row = await db.get(ClinicTemplate, template_id, with_for_update=True)
                if row is None:
                    raise NotFoundError()
                if command.defaults.business_type != _view(row).business_type:
                    raise ConflictError()
                row.name, row.kind = command.name, command.kind
                row.defaults = command.defaults.model_dump(mode="json")
                await db.flush()
                _audit(db, context, "template_saved", row.id)
                await db.refresh(row)
                return _view(row)
        except IntegrityError:
            raise ConflictError() from None

    async def delete(self, context: PlatformContext, template_id: UUID) -> None:
        """Clinics already made from it keep their settings."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.get(ClinicTemplate, template_id)
            if row is None:
                raise NotFoundError()
            await db.delete(row)
            _audit(db, context, "template_deleted", template_id)


def _audit(db: AsyncSession, context: PlatformContext, action: str, template_id: UUID) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action=action,
            request_id=context.request_id,
            resource_id=template_id,
        )
    )
