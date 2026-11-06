"""Features switched on clinic by clinic before they reach everyone.

The keys are fixed here and seeded by migration 0020; anything else is refused. A
clinic learns its own switched-on features from GET /tenants/current.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.identity.sessions import platform_scope
from app.platform.models import FeatureFlag, FeatureFlagClinic, PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.tenants.models import Tenant

FeatureKey = Literal["web_chat", "whatsapp", "flow_builder"]
FEATURE_KEYS: tuple[FeatureKey, ...] = ("web_chat", "whatsapp", "flow_builder")
MAX_CLINICS = 500


class FlagClinic(BaseModel):
    tenant_id: UUID
    name: str


class FlagView(BaseModel):
    key: FeatureKey
    everyone: bool
    clinics: list[FlagClinic]


class SaveFlag(BaseModel):
    model_config = ConfigDict(extra="forbid")
    everyone: bool
    # Clinics that have it while it isn't on for everyone; kept when it is.
    tenant_ids: list[UUID] = Field(default_factory=lambda: list[UUID](), max_length=MAX_CLINICS)


class ClinicFlag(BaseModel):
    key: FeatureKey
    on: bool
    # "everyone" when it's on for every clinic, "clinic" when chosen for this one.
    via: Literal["everyone", "clinic"] | None


class SetClinicFlag(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool


async def enabled_for(session: AsyncSession, tenant_id: UUID) -> list[FeatureKey]:
    """The features one clinic has. Runs inside that clinic's own scope."""
    chosen = exists().where(
        FeatureFlagClinic.key == FeatureFlag.key, FeatureFlagClinic.tenant_id == tenant_id
    )
    keys = await session.scalars(
        select(FeatureFlag.key).where(or_(FeatureFlag.everyone, chosen)).order_by(FeatureFlag.key)
    )
    return [key for key in FEATURE_KEYS if key in set(keys)]


class PlatformFlagService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def all(self, context: PlatformContext) -> list[FlagView]:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            return await _views(db)

    async def save(self, context: PlatformContext, key: FeatureKey, command: SaveFlag) -> FlagView:
        """Set who has a feature: everyone, or exactly the clinics listed."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            flag = await db.scalar(
                select(FeatureFlag).where(FeatureFlag.key == key).with_for_update()
            )
            if flag is None:
                raise NotFoundError()
            wanted = set(command.tenant_ids)
            if wanted:
                known = set(await db.scalars(select(Tenant.id).where(Tenant.id.in_(list(wanted)))))
                if known != wanted:
                    raise NotFoundError()
            flag.everyone = command.everyone
            await db.execute(
                delete(FeatureFlagClinic).where(
                    FeatureFlagClinic.key == key, FeatureFlagClinic.tenant_id.not_in(list(wanted))
                )
            )
            if wanted:
                await db.execute(
                    insert(FeatureFlagClinic)
                    .values([{"key": key, "tenant_id": tenant} for tenant in wanted])
                    .on_conflict_do_nothing()
                )
            _audit(db, context, None)
            await db.flush()
            return next(view for view in await _views(db) if view.key == key)

    async def clinic(self, context: PlatformContext, tenant_id: UUID) -> list[ClinicFlag]:
        """Every feature, and whether this clinic has it."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            if await db.get(Tenant, tenant_id) is None:
                raise NotFoundError()
            return await _clinic_flags(db, tenant_id)

    async def set_clinic(
        self, context: PlatformContext, key: FeatureKey, tenant_id: UUID, command: SetClinicFlag
    ) -> list[ClinicFlag]:
        """Choose or unchoose one clinic. A feature on for everyone stays on regardless."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            if await db.get(Tenant, tenant_id) is None:
                raise NotFoundError()
            if command.on:
                await db.execute(
                    insert(FeatureFlagClinic)
                    .values(key=key, tenant_id=tenant_id)
                    .on_conflict_do_nothing()
                )
            else:
                await db.execute(
                    delete(FeatureFlagClinic).where(
                        FeatureFlagClinic.key == key, FeatureFlagClinic.tenant_id == tenant_id
                    )
                )
            _audit(db, context, tenant_id)
            return await _clinic_flags(db, tenant_id)


def _audit(db: AsyncSession, context: PlatformContext, tenant_id: UUID | None) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action="feature_flag_changed",
            request_id=context.request_id,
            tenant_id=tenant_id,
        )
    )


async def _views(db: AsyncSession) -> list[FlagView]:
    flags = {flag.key: flag for flag in await db.scalars(select(FeatureFlag))}
    chosen: dict[str, list[FlagClinic]] = {key: [] for key in flags}
    rows = await db.execute(
        select(FeatureFlagClinic.key, Tenant.id, Tenant.name)
        .join(Tenant, Tenant.id == FeatureFlagClinic.tenant_id)
        .order_by(Tenant.name, Tenant.id)
    )
    for key, tenant_id, name in rows:
        chosen.setdefault(key, []).append(FlagClinic(tenant_id=tenant_id, name=name))
    return [
        FlagView(key=key, everyone=flags[key].everyone, clinics=chosen.get(key, []))
        for key in FEATURE_KEYS
        if key in flags
    ]


async def _clinic_flags(db: AsyncSession, tenant_id: UUID) -> list[ClinicFlag]:
    everyone = {flag.key: flag.everyone for flag in await db.scalars(select(FeatureFlag))}
    chosen = set(
        await db.scalars(
            select(FeatureFlagClinic.key).where(FeatureFlagClinic.tenant_id == tenant_id)
        )
    )
    result: list[ClinicFlag] = []
    for key in FEATURE_KEYS:
        if key not in everyone:
            continue
        via: Literal["everyone", "clinic"] | None = (
            "everyone" if everyone[key] else "clinic" if key in chosen else None
        )
        result.append(ClinicFlag(key=key, on=via is not None, via=via))
    return result
