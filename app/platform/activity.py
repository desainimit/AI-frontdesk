"""The activity logs and open support visits, for the Security page.

The platform log is append-only; reading it is itself written to it. A clinic's own
log is read through the platform policy on audit_events (migration 0018), which
allows reading and nothing else.
"""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Select, and_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.audit.models import AuditEvent
from app.core.errors import NotFoundError
from app.identity.models import Account, AccountSession
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.tenants.models import Tenant
from app.users.models import User


class PlatformActivity(BaseModel):
    id: UUID
    created_at: datetime
    action: str
    account_id: UUID
    email: str
    tenant_id: UUID | None
    clinic: str | None
    support_session_id: UUID | None
    resource_id: UUID | None
    http_method: str | None
    route: str | None


class ClinicActivity(BaseModel):
    id: UUID
    created_at: datetime
    action: str
    actor_type: str
    # A clinic member's name, a platform administrator's email, or null for the system.
    actor: str | None
    resource_type: str
    resource_id: UUID | None
    support_session_id: UUID | None
    call_id: UUID | None


class OpenVisit(BaseModel):
    id: UUID
    account_id: UUID
    email: str
    tenant_id: UUID
    clinic: str
    reason: str
    expires_at: datetime


class ActivityFilter(BaseModel):
    action: str | None = None
    account_id: UUID | None = None
    tenant_id: UUID | None = None
    since: datetime | None = None
    until: datetime | None = None


class PlatformActivityService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def platform_log(
        self, context: PlatformContext, limit: int, offset: int, where: ActivityFilter
    ) -> list[PlatformActivity]:
        """Sign-ins, security changes and support visits, newest first."""
        require_platform_permission(context, PlatformPermission.SUPPORT_AUDIT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            query = (
                select(PlatformAuditEvent, Account.email, Tenant.name)
                .join(Account, Account.id == PlatformAuditEvent.user_id)
                .outerjoin(Tenant, Tenant.id == PlatformAuditEvent.tenant_id)
            )
            if where.action:
                query = query.where(PlatformAuditEvent.action == where.action)
            if where.account_id:
                query = query.where(PlatformAuditEvent.user_id == where.account_id)
            if where.tenant_id:
                query = query.where(PlatformAuditEvent.tenant_id == where.tenant_id)
            if where.since:
                query = query.where(PlatformAuditEvent.created_at >= where.since)
            if where.until:
                query = query.where(PlatformAuditEvent.created_at <= where.until)
            rows = await db.execute(
                query.order_by(PlatformAuditEvent.created_at.desc(), PlatformAuditEvent.id)
                .limit(limit)
                .offset(offset)
            )
            found = [
                PlatformActivity(
                    id=event.id,
                    created_at=event.created_at,
                    action=event.action,
                    account_id=event.user_id,
                    email=email,
                    tenant_id=event.tenant_id,
                    clinic=clinic,
                    support_session_id=event.support_session_id,
                    resource_id=event.resource_id,
                    http_method=event.http_method,
                    route=event.route,
                )
                for event, email, clinic in rows
            ]
            _viewed(db, context, None)
            return found

    async def clinic_log(
        self,
        context: PlatformContext,
        tenant_id: UUID,
        limit: int,
        offset: int,
        where: ActivityFilter,
    ) -> list[ClinicActivity]:
        """One clinic's own activity log, newest first."""
        require_platform_permission(context, PlatformPermission.SUPPORT_AUDIT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            if await db.get(Tenant, tenant_id) is None:
                raise NotFoundError()
            admin = aliased(Account)
            query = (
                select(AuditEvent, User.display_name, admin.email)
                .outerjoin(
                    User,
                    and_(User.tenant_id == AuditEvent.tenant_id, User.id == AuditEvent.actor_id),
                )
                .outerjoin(admin, admin.id == AuditEvent.platform_user_id)
                .where(AuditEvent.tenant_id == tenant_id)
            )
            if where.action:
                query = query.where(AuditEvent.action == where.action)
            if where.since:
                query = query.where(AuditEvent.created_at >= where.since)
            if where.until:
                query = query.where(AuditEvent.created_at <= where.until)
            rows = await db.execute(
                query.order_by(AuditEvent.created_at.desc(), AuditEvent.id)
                .limit(limit)
                .offset(offset)
            )
            found = [
                ClinicActivity(
                    id=event.id,
                    created_at=event.created_at,
                    action=event.action,
                    actor_type=event.actor_type,
                    actor=member or admin_email,
                    resource_type=event.resource_type,
                    resource_id=event.resource_id,
                    support_session_id=event.support_session_id,
                    call_id=event.call_id,
                )
                for event, member, admin_email in rows
            ]
            _viewed(db, context, tenant_id)
            return found

    async def visits(self, context: PlatformContext) -> list[OpenVisit]:
        """Support visits that are still open, the soonest to end first."""
        require_platform_permission(context, PlatformPermission.SUPPORT_AUDIT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            rows = await db.execute(
                _open_visits()
                .add_columns(Account.email, Tenant.name)
                .join(Account, Account.id == AccountSession.account_id)
                .join(Tenant, Tenant.id == AccountSession.tenant_id)
                .order_by(AccountSession.support_expires_at)
            )
            return [
                OpenVisit(
                    id=row.support_id,
                    account_id=row.account_id,
                    email=email,
                    tenant_id=row.tenant_id,
                    clinic=clinic,
                    reason=row.support_reason or "",
                    expires_at=row.support_expires_at,
                )
                for row, email, clinic in rows
                if row.support_id and row.tenant_id and row.support_expires_at
            ]

    async def end_visit(self, context: PlatformContext, visit_id: UUID) -> None:
        """Close a support visit now; that administrator stays signed in, outside the clinic."""
        require_platform_permission(context, PlatformPermission.SUPPORT_REVOKE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            row = await db.scalar(
                _open_visits().where(AccountSession.support_id == visit_id).with_for_update()
            )
            if row is None:
                raise NotFoundError()
            db.add(
                PlatformAuditEvent(
                    user_id=context.user_id,
                    action="support_revoked",
                    request_id=context.request_id,
                    tenant_id=row.tenant_id,
                    support_session_id=row.support_id,
                    resource_id=row.account_id,
                )
            )
            row.tenant_id = None
            row.support_id, row.support_reason, row.support_expires_at = None, None, None


def _open_visits() -> Select[tuple[AccountSession]]:
    now = datetime.now(UTC)
    return select(AccountSession).where(
        AccountSession.support_id.is_not(None),
        AccountSession.revoked_at.is_(None),
        AccountSession.expires_at > now,
        AccountSession.support_expires_at > now,
    )


def _viewed(db: AsyncSession, context: PlatformContext, tenant_id: UUID | None) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action="audit_viewed",
            request_id=context.request_id,
            tenant_id=tenant_id,
        )
    )
