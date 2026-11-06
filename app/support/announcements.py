"""Banners platform administrators show in clinic panels, and closing one.

A banner shows between its start and end to every clinic, or only to the chosen ones.
Closing it hides it for that person only.
"""

from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.context import RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import enter_tenant_scope
from app.core.errors import NotFoundError
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.support.models import Announcement, AnnouncementClinic, AnnouncementDismissal
from app.tenants.models import Tenant

Tone = Literal["info", "warning"]
MAX_CLINICS = 500


class Banner(BaseModel):
    id: UUID
    title: str
    body: str
    tone: Tone


class AnnouncementClinicView(BaseModel):
    tenant_id: UUID
    name: str


class AnnouncementView(Banner):
    everyone: bool
    clinics: list[AnnouncementClinicView]
    starts_at: datetime
    ends_at: datetime | None
    created_at: datetime
    # scheduled, showing or ended, worked out from the times.
    state: Literal["scheduled", "showing", "ended"]


class SaveAnnouncement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(default="", max_length=1000)
    tone: Tone = "info"
    everyone: bool = True
    tenant_ids: list[UUID] = Field(default_factory=lambda: list[UUID](), max_length=MAX_CLINICS)
    # Missing: from now.
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    @model_validator(mode="after")
    def sensible(self) -> "SaveAnnouncement":
        if not self.everyone and not self.tenant_ids:
            raise ValueError("Choose at least one clinic, or show it to every clinic")
        if self.ends_at and self.ends_at <= (self.starts_at or datetime.now(UTC)):
            raise ValueError("The end must come after the start")
        return self


def _viewer(context: RequestContext) -> UUID:
    viewer = context.actor_id or context.platform_user_id
    if viewer is None:
        raise NotFoundError()
    return viewer


class ClinicAnnouncementService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def showing(self, context: RequestContext) -> list[Banner]:
        """Banners for this clinic right now that this person hasn't closed, newest first."""
        require_permission(context, Permission.TENANT_READ)
        viewer = _viewer(context)
        now = datetime.now(UTC)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            chosen = exists().where(
                AnnouncementClinic.announcement_id == Announcement.id,
                AnnouncementClinic.tenant_id == context.tenant_id,
            )
            closed = exists().where(
                AnnouncementDismissal.announcement_id == Announcement.id,
                AnnouncementDismissal.viewer_id == viewer,
            )
            rows = await db.scalars(
                select(Announcement)
                .where(
                    Announcement.starts_at <= now,
                    or_(Announcement.ends_at.is_(None), Announcement.ends_at > now),
                    or_(Announcement.everyone, chosen),
                    ~closed,
                )
                .order_by(Announcement.starts_at.desc())
                .limit(3)
            )
            return [
                Banner(id=row.id, title=row.title, body=row.body, tone=cast(Tone, row.tone))
                for row in rows
            ]

    async def dismiss(self, context: RequestContext, announcement_id: UUID) -> None:
        require_permission(context, Permission.TENANT_READ)
        viewer = _viewer(context)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            if await db.get(Announcement, announcement_id) is None:
                raise NotFoundError()
            await db.execute(
                insert(AnnouncementDismissal)
                .values(announcement_id=announcement_id, viewer_id=viewer)
                .on_conflict_do_nothing()
            )


class PlatformAnnouncementService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def all(self, context: PlatformContext) -> list[AnnouncementView]:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            rows = list(
                await db.scalars(select(Announcement).order_by(Announcement.starts_at.desc()))
            )
            return await _views(db, rows)

    async def create(self, context: PlatformContext, command: SaveAnnouncement) -> AnnouncementView:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = Announcement(created_by=context.user_id, starts_at=datetime.now(UTC))
            _apply(row, command)
            db.add(row)
            await db.flush()
            await _set_clinics(db, row.id, command)
            _audit(db, context, "announcement_created", row.id)
            await db.flush()
            return (await _views(db, [row]))[0]

    async def save(
        self, context: PlatformContext, announcement_id: UUID, command: SaveAnnouncement
    ) -> AnnouncementView:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.get(Announcement, announcement_id, with_for_update=True)
            if row is None:
                raise NotFoundError()
            _apply(row, command)
            await _set_clinics(db, row.id, command)
            _audit(db, context, "announcement_saved", row.id)
            await db.flush()
            await db.refresh(row)
            return (await _views(db, [row]))[0]

    async def end(self, context: PlatformContext, announcement_id: UUID) -> AnnouncementView:
        """Stop showing it now; it stays in the list as ended."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.get(Announcement, announcement_id, with_for_update=True)
            if row is None:
                raise NotFoundError()
            now = datetime.now(UTC)
            row.ends_at = now
            if row.starts_at > now:
                row.starts_at = now
            _audit(db, context, "announcement_ended", row.id)
            await db.flush()
            await db.refresh(row)
            return (await _views(db, [row]))[0]

    async def delete(self, context: PlatformContext, announcement_id: UUID) -> None:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.get(Announcement, announcement_id)
            if row is None:
                raise NotFoundError()
            await db.delete(row)
            _audit(db, context, "announcement_deleted", announcement_id)


def _apply(row: Announcement, command: SaveAnnouncement) -> None:
    row.title, row.body, row.tone, row.everyone = (
        command.title,
        command.body,
        command.tone,
        command.everyone,
    )
    if command.starts_at is not None:
        row.starts_at = command.starts_at
    row.ends_at = command.ends_at


async def _set_clinics(db: AsyncSession, announcement_id: UUID, command: SaveAnnouncement) -> None:
    wanted = [] if command.everyone else list(dict.fromkeys(command.tenant_ids))
    if wanted:
        known = set(await db.scalars(select(Tenant.id).where(Tenant.id.in_(wanted))))
        if known != set(wanted):
            raise NotFoundError()
    await db.execute(
        delete(AnnouncementClinic).where(AnnouncementClinic.announcement_id == announcement_id)
    )
    if wanted:
        await db.execute(
            insert(AnnouncementClinic).values(
                [{"announcement_id": announcement_id, "tenant_id": tenant} for tenant in wanted]
            )
        )


def _audit(db: AsyncSession, context: PlatformContext, action: str, announcement_id: UUID) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action=action,
            request_id=context.request_id,
            resource_id=announcement_id,
        )
    )


async def _views(db: AsyncSession, rows: list[Announcement]) -> list[AnnouncementView]:
    ids = [row.id for row in rows]
    clinics: dict[UUID, list[AnnouncementClinicView]] = {identity: [] for identity in ids}
    if ids:
        listed = await db.execute(
            select(AnnouncementClinic.announcement_id, Tenant.id, Tenant.name)
            .join(Tenant, Tenant.id == AnnouncementClinic.tenant_id)
            .where(AnnouncementClinic.announcement_id.in_(ids))
            .order_by(Tenant.name)
        )
        for announcement_id, tenant_id, name in listed:
            clinics[announcement_id].append(AnnouncementClinicView(tenant_id=tenant_id, name=name))
    now = datetime.now(UTC)
    return [
        AnnouncementView(
            id=row.id,
            title=row.title,
            body=row.body,
            tone=cast(Tone, row.tone),
            everyone=row.everyone,
            clinics=clinics[row.id],
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            created_at=row.created_at,
            state="scheduled"
            if row.starts_at > now
            else "ended"
            if row.ends_at is not None and row.ends_at <= now
            else "showing",
        )
        for row in rows
    ]
