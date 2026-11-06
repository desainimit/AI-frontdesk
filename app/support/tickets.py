"""A clinic's support tickets to the platform team, and the replies on them.

open: the platform team owes a reply. waiting: the clinic does. closed: done; a new
message from the clinic opens it again. Replies notify inside the panels only.
"""

from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import enter_tenant_scope
from app.core.errors import AuthorizationError, NotFoundError
from app.identity.models import Account
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.support.models import SupportMessage, SupportTicket
from app.tenants.models import Tenant
from app.users.models import User

Status = Literal["open", "waiting", "closed"]
Priority = Literal["low", "normal", "high", "urgent"]
# The platform queue: what needs a reply first, then the most urgent, then the oldest.
PRIORITY_ORDER = case(
    {"urgent": 0, "high": 1, "normal": 2, "low": 3}, value=SupportTicket.priority, else_=4
)


class SupportTicketView(BaseModel):
    id: UUID
    tenant_id: UUID
    clinic: str
    subject: str
    status: Status
    priority: Priority
    opened_by: str
    created_at: datetime
    last_reply_at: datetime
    last_reply_from: Literal["clinic", "platform"]


class SupportMessageView(BaseModel):
    id: UUID
    author: str
    from_platform: bool
    body: str
    created_at: datetime


class SupportThread(SupportTicketView):
    messages: list[SupportMessageView]


class OpenTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    priority: Priority = "normal"


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=4000)


class ClinicTicketChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A clinic can only close its ticket; replying opens it again.
    status: Literal["closed"]


class PlatformTicketChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status | None = None
    priority: Priority | None = None


opener = aliased(User)


def _tickets() -> Select[tuple[SupportTicket, str, str]]:
    return (
        select(SupportTicket, Tenant.name, opener.display_name)
        .join(Tenant, Tenant.id == SupportTicket.tenant_id)
        .join(
            opener,
            (opener.tenant_id == SupportTicket.tenant_id) & (opener.id == SupportTicket.opened_by),
        )
    )


def _ticket_view(ticket: SupportTicket, clinic: str, opened_by: str) -> SupportTicketView:
    return SupportTicketView(
        id=ticket.id,
        tenant_id=ticket.tenant_id,
        clinic=clinic,
        subject=ticket.subject,
        status=cast(Status, ticket.status),
        priority=cast(Priority, ticket.priority),
        opened_by=opened_by,
        created_at=ticket.created_at,
        last_reply_at=ticket.last_reply_at,
        last_reply_from=cast(Literal["clinic", "platform"], ticket.last_reply_from),
    )


async def _thread(db: AsyncSession, ticket_id: UUID, tenant_id: UUID | None) -> SupportThread:
    query = _tickets().where(SupportTicket.id == ticket_id)
    if tenant_id is not None:
        query = query.where(SupportTicket.tenant_id == tenant_id)
    found = (await db.execute(query)).first()
    if found is None:
        raise NotFoundError()
    ticket, clinic, opened_by = found
    member, admin = aliased(User), aliased(Account)
    rows = await db.execute(
        select(SupportMessage, member.display_name, admin.display_name)
        .outerjoin(
            member,
            (member.tenant_id == SupportMessage.tenant_id)
            & (member.id == SupportMessage.author_user_id),
        )
        .outerjoin(admin, admin.id == SupportMessage.author_account_id)
        .where(SupportMessage.tenant_id == ticket.tenant_id, SupportMessage.ticket_id == ticket.id)
        .order_by(SupportMessage.created_at, SupportMessage.id)
    )
    messages = [
        SupportMessageView(
            id=message.id,
            # Clinics see the platform team, not which administrator wrote.
            author=member_name or admin_name or "",
            from_platform=message.author_account_id is not None,
            body=message.body,
            created_at=message.created_at,
        )
        for message, member_name, admin_name in rows
    ]
    return SupportThread(**_ticket_view(ticket, clinic, opened_by).model_dump(), messages=messages)


def _member(context: RequestContext) -> UUID:
    # A visiting platform administrator answers from Super Admin, not from the clinic.
    if context.actor_type != ActorType.USER or context.actor_id is None:
        raise AuthorizationError()
    return context.actor_id


class ClinicSupportService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def tickets(
        self, context: RequestContext, limit: int, offset: int
    ) -> list[SupportTicketView]:
        require_permission(context, Permission.SUPPORT_USE)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            rows = await db.execute(
                _tickets()
                .where(SupportTicket.tenant_id == context.tenant_id)
                .order_by(SupportTicket.last_reply_at.desc(), SupportTicket.id)
                .limit(limit)
                .offset(offset)
            )
            return [_ticket_view(*row) for row in rows]

    async def waiting(self, context: RequestContext) -> int:
        """Tickets where the platform team replied and the clinic hasn't yet."""
        require_permission(context, Permission.SUPPORT_USE)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            count = await db.scalar(
                select(func.count())
                .select_from(SupportTicket)
                .where(
                    SupportTicket.tenant_id == context.tenant_id, SupportTicket.status == "waiting"
                )
            )
            return int(count or 0)

    async def get(self, context: RequestContext, ticket_id: UUID) -> SupportThread:
        require_permission(context, Permission.SUPPORT_USE)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            thread = await _thread(db, ticket_id, context.tenant_id)
        for message in thread.messages:
            if message.from_platform:
                message.author = ""
        return thread

    async def open(self, context: RequestContext, command: OpenTicket) -> SupportThread:
        require_permission(context, Permission.SUPPORT_USE)
        author = _member(context)
        now = datetime.now(UTC)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            ticket = SupportTicket(
                tenant_id=context.tenant_id,
                subject=command.subject,
                priority=command.priority,
                opened_by=author,
                last_reply_at=now,
                last_reply_from="clinic",
            )
            db.add(ticket)
            await db.flush()
            db.add(
                SupportMessage(
                    tenant_id=context.tenant_id,
                    ticket_id=ticket.id,
                    author_user_id=author,
                    body=command.body,
                )
            )
            await db.flush()
            return await _thread(db, ticket.id, context.tenant_id)

    async def reply(
        self, context: RequestContext, ticket_id: UUID, command: Reply
    ) -> SupportThread:
        require_permission(context, Permission.SUPPORT_USE)
        author = _member(context)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            ticket = await _locked(db, ticket_id, context.tenant_id)
            db.add(
                SupportMessage(
                    tenant_id=ticket.tenant_id,
                    ticket_id=ticket.id,
                    author_user_id=author,
                    body=command.body,
                )
            )
            ticket.status, ticket.last_reply_from = "open", "clinic"
            ticket.last_reply_at = datetime.now(UTC)
            await db.flush()
            return await _thread(db, ticket.id, context.tenant_id)

    async def close(
        self, context: RequestContext, ticket_id: UUID, command: ClinicTicketChange
    ) -> SupportThread:
        require_permission(context, Permission.SUPPORT_USE)
        _member(context)
        async with self._sessions.begin() as db:
            await enter_tenant_scope(db, context)
            ticket = await _locked(db, ticket_id, context.tenant_id)
            ticket.status = command.status
            await db.flush()
            return await _thread(db, ticket.id, context.tenant_id)


class PlatformSupportService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def queue(
        self,
        context: PlatformContext,
        limit: int,
        offset: int,
        *,
        status: Status | None = None,
        tenant_id: UUID | None = None,
    ) -> list[SupportTicketView]:
        """Tickets of every clinic: open ones first, the most urgent and oldest at the top."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            query = _tickets()
            if status is not None:
                query = query.where(SupportTicket.status == status)
            if tenant_id is not None:
                query = query.where(SupportTicket.tenant_id == tenant_id)
            rows = await db.execute(
                query.order_by(
                    case({"open": 0, "waiting": 1}, value=SupportTicket.status, else_=2),
                    PRIORITY_ORDER,
                    SupportTicket.last_reply_at,
                    SupportTicket.id,
                )
                .limit(limit)
                .offset(offset)
            )
            return [_ticket_view(*row) for row in rows]

    async def get(self, context: PlatformContext, ticket_id: UUID) -> SupportThread:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            thread = await _thread(db, ticket_id, None)
            _audit(db, context, "support_ticket_viewed", thread.tenant_id, ticket_id)
            return thread

    async def reply(
        self, context: PlatformContext, ticket_id: UUID, command: Reply
    ) -> SupportThread:
        """Answer the clinic; the ticket then waits on them."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            ticket = await _locked(db, ticket_id, None)
            db.add(
                SupportMessage(
                    tenant_id=ticket.tenant_id,
                    ticket_id=ticket.id,
                    author_account_id=context.user_id,
                    body=command.body,
                )
            )
            ticket.status, ticket.last_reply_from = "waiting", "platform"
            ticket.last_reply_at = datetime.now(UTC)
            _audit(db, context, "support_ticket_replied", ticket.tenant_id, ticket.id)
            await db.flush()
            return await _thread(db, ticket.id, None)

    async def change(
        self, context: PlatformContext, ticket_id: UUID, command: PlatformTicketChange
    ) -> SupportThread:
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            ticket = await _locked(db, ticket_id, None)
            if command.status is not None:
                ticket.status = command.status
            if command.priority is not None:
                ticket.priority = command.priority
            _audit(db, context, "support_ticket_changed", ticket.tenant_id, ticket.id)
            await db.flush()
            return await _thread(db, ticket.id, None)


async def _locked(db: AsyncSession, ticket_id: UUID, tenant_id: UUID | None) -> SupportTicket:
    query = select(SupportTicket).where(SupportTicket.id == ticket_id)
    if tenant_id is not None:
        query = query.where(SupportTicket.tenant_id == tenant_id)
    ticket = await db.scalar(query.with_for_update())
    if ticket is None:
        raise NotFoundError()
    return ticket


def _audit(
    db: AsyncSession, context: PlatformContext, action: str, tenant_id: UUID, ticket_id: UUID
) -> None:
    db.add(
        PlatformAuditEvent(
            user_id=context.user_id,
            action=action,
            request_id=context.request_id,
            tenant_id=tenant_id,
            resource_id=ticket_id,
        )
    )
