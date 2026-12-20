"""Every account on the platform, which clinics it belongs to, and locking it out.

Reads go through the platform policies on memberships (migration 0018). Locking a
platform administrator is refused here and again by a database trigger.
"""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database.search import contains
from app.core.errors import ConflictError, NotFoundError
from app.identity.models import Account, AccountMfa, AccountSession
from app.identity.service import revoke_sessions
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.rbac.models import TenantRole
from app.tenants.models import Tenant
from app.users.models import User

AccountState = Literal["active", "locked"]


class Membership(BaseModel):
    tenant_id: UUID
    clinic: str
    role: str
    # False when the clinic removed this person; the account itself may still work.
    is_active: bool
    # False while the invitation is unanswered.
    accepted: bool


class PlatformAccount(BaseModel):
    id: UUID
    email: str
    display_name: str
    is_active: bool
    is_platform_admin: bool
    two_step: bool
    # The newest sign-in; null when the person never signed in.
    last_sign_in_at: datetime | None
    # Sign-ins that have not ended or expired.
    active_sessions: int
    created_at: datetime
    memberships: list[Membership]


class AccountStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_active: bool


class PlatformPeopleService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def list(
        self,
        context: PlatformContext,
        limit: int,
        offset: int,
        *,
        q: str | None = None,
        state: AccountState | None = None,
        tenant_id: UUID | None = None,
    ) -> list[PlatformAccount]:
        """Accounts by email, with their clinics."""
        require_platform_permission(context, PlatformPermission.IDENTITY_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            query = select(Account)
            search = contains(q, Account.email, Account.display_name)
            if search is not None:
                query = query.where(search)
            if state is not None:
                query = query.where(Account.is_active.is_(state == "active"))
            if tenant_id is not None:
                query = query.where(
                    Account.id.in_(select(User.account_id).where(User.tenant_id == tenant_id))
                )
            accounts = list(
                await db.scalars(
                    query.order_by(Account.email, Account.id).limit(limit).offset(offset)
                )
            )
            return await _views(db, accounts)

    async def get(self, context: PlatformContext, account_id: UUID) -> PlatformAccount:
        require_platform_permission(context, PlatformPermission.IDENTITY_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            account = await db.get(Account, account_id)
            if account is None:
                raise NotFoundError()
            return (await _views(db, [account]))[0]

    async def set_active(
        self, context: PlatformContext, account_id: UUID, command: AccountStatus
    ) -> PlatformAccount:
        """Lock an account out of every clinic (signing it out), or let it back in."""
        require_platform_permission(context, PlatformPermission.IDENTITY_MANAGE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            account = await db.scalar(
                select(Account).where(Account.id == account_id).with_for_update()
            )
            if account is None:
                raise NotFoundError()
            if account.id == context.user_id or account.is_platform_admin:
                raise ConflictError()
            if account.is_active != command.is_active:
                account.is_active = command.is_active
                if not command.is_active:
                    await revoke_sessions(db, account.id)
                _audit(
                    db,
                    context,
                    "account_unlocked" if command.is_active else "account_locked",
                    account.id,
                )
                await db.flush()
            return (await _views(db, [account]))[0]

    async def sign_out(self, context: PlatformContext, account_id: UUID) -> None:
        """End every sign-in of another account."""
        require_platform_permission(context, PlatformPermission.IDENTITY_MANAGE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            if account_id == context.user_id:
                raise ConflictError()
            if await db.get(Account, account_id) is None:
                raise NotFoundError()
            await revoke_sessions(db, account_id)
            _audit(db, context, "account_signed_out", account_id)


def _audit(db: AsyncSession, context: PlatformContext, action: str, account_id: UUID) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action=action,
            request_id=context.request_id,
            resource_id=account_id,
        )
    )


async def _views(db: AsyncSession, accounts: list[Account]) -> list[PlatformAccount]:
    ids = [account.id for account in accounts]
    if not ids:
        return []
    now = datetime.now(UTC)
    memberships: dict[UUID, list[Membership]] = {account_id: [] for account_id in ids}
    rows = await db.execute(
        select(User, Tenant.name, TenantRole.name)
        .join(Tenant, Tenant.id == User.tenant_id)
        .join(
            TenantRole, (TenantRole.tenant_id == User.tenant_id) & (TenantRole.id == User.role_id)
        )
        .where(User.account_id.in_(ids))
        .order_by(Tenant.name, Tenant.id)
    )
    for user, clinic, role in rows:
        memberships[user.account_id].append(
            Membership(
                tenant_id=user.tenant_id,
                clinic=clinic,
                role=role,
                is_active=user.is_active,
                accepted=user.accepted_at is not None,
            )
        )
    two_step = set(
        await db.scalars(
            select(AccountMfa.account_id).where(
                AccountMfa.account_id.in_(ids), AccountMfa.enabled_at.is_not(None)
            )
        )
    )
    last = dict(
        (
            await db.execute(
                select(AccountSession.account_id, func.max(AccountSession.created_at))
                .where(AccountSession.account_id.in_(ids))
                .group_by(AccountSession.account_id)
            )
        )
        .tuples()
        .all()
    )
    live = dict(
        (
            await db.execute(
                select(AccountSession.account_id, func.count())
                .where(
                    AccountSession.account_id.in_(ids),
                    AccountSession.revoked_at.is_(None),
                    AccountSession.expires_at > now,
                )
                .group_by(AccountSession.account_id)
            )
        )
        .tuples()
        .all()
    )
    return [
        PlatformAccount(
            id=account.id,
            email=account.email,
            display_name=account.display_name,
            is_active=account.is_active,
            is_platform_admin=account.is_platform_admin,
            two_step=account.id in two_step,
            last_sign_in_at=last.get(account.id),
            active_sessions=live.get(account.id, 0),
            created_at=account.created_at,
            memberships=memberships[account.id],
        )
        for account in accounts
    ]
