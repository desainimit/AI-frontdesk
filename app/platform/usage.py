"""How many model tokens each clinic used, for a platform administrator.

Every reply counts, the test chat included: those tokens are billed like any other.
`test_tokens` says how many of them came from the test chat.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import AiTurn
from app.core.errors import NotFoundError
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.tenants.models import Tenant

MAX_RANGE_DAYS = 366


class TokenTotals(BaseModel):
    replies: int
    input_tokens: int
    output_tokens: int
    # Of input_tokens, those read from the provider's cache at a lower price.
    cached_tokens: int
    # Input and output tokens of replies in the test chat.
    test_tokens: int
    # US dollars for the model: replies and the quick checks beside them.
    cost_usd: float


class ClinicTokens(TokenTotals):
    tenant_id: UUID
    name: str
    last_used_at: datetime


class DayTokens(TokenTotals):
    day: date


def _totals() -> tuple[Any, ...]:
    tokens = AiTurn.input_tokens + AiTurn.output_tokens
    return (
        func.count(),
        func.coalesce(func.sum(AiTurn.input_tokens), 0),
        func.coalesce(func.sum(AiTurn.output_tokens), 0),
        func.coalesce(func.sum(AiTurn.cached_tokens), 0),
        func.coalesce(func.sum(tokens).filter(AiTurn.channel == "test"), 0),
        func.coalesce(func.sum(AiTurn.cost_usd + AiTurn.checks_cost_usd), 0),
    )


def _read(row: Any) -> dict[str, Any]:
    return {
        "replies": row[0],
        "input_tokens": int(row[1]),
        "output_tokens": int(row[2]),
        "cached_tokens": int(row[3]),
        "test_tokens": int(row[4]),
        "cost_usd": round(float(row[5]), 4),
    }


def valid_range(start: date, end: date) -> bool:
    return start <= end and (end - start).days <= MAX_RANGE_DAYS


def _between(start: date, end: date) -> tuple[Any, ...]:
    return (
        AiTurn.created_at >= datetime.combine(start, time.min, UTC),
        AiTurn.created_at < datetime.combine(end + timedelta(days=1), time.min, UTC),
    )


class PlatformUsageService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def clinics(self, context: PlatformContext, start: date, end: date) -> list[ClinicTokens]:
        """Clinics that used the model in the range, the heaviest first."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        between = _between(start, end)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            used = func.sum(AiTurn.input_tokens + AiTurn.output_tokens)
            rows = await session.execute(
                select(Tenant.id, Tenant.name, func.max(AiTurn.created_at), *_totals())
                .join(Tenant, Tenant.id == AiTurn.tenant_id)
                .where(*between)
                .group_by(Tenant.id, Tenant.name)
                .order_by(used.desc(), Tenant.name, Tenant.id)
            )
            session.add(
                PlatformAuditEvent(
                    user_id=context.user_id, action="usage_viewed", request_id=context.request_id
                )
            )
            return [
                ClinicTokens(tenant_id=row[0], name=row[1], last_used_at=row[2], **_read(row[3:]))
                for row in rows
            ]

    async def clinic(
        self, context: PlatformContext, tenant_id: UUID, start: date, end: date
    ) -> list[DayTokens]:
        """One clinic, day by day; days without replies are left out."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        between = _between(start, end)
        day = cast(AiTurn.created_at, Date)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            if await session.get(Tenant, tenant_id) is None:
                raise NotFoundError()
            rows = await session.execute(
                select(day, *_totals())
                .where(AiTurn.tenant_id == tenant_id, *between)
                .group_by(day)
                .order_by(day)
            )
            session.add(
                PlatformAuditEvent(
                    user_id=context.user_id,
                    action="usage_viewed",
                    request_id=context.request_id,
                    tenant_id=tenant_id,
                )
            )
            return [DayTokens(day=row[0], **_read(row[1:])) for row in rows]
