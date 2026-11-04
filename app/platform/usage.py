"""What each clinic used of paid services and what it cost, for a platform administrator.

The AI model's tokens and cost come from every reply, the test chat included: those
tokens are billed like any other (`test_tokens` says how many). Calls add speech
recognition, voices and phone minutes (app/voice/usage.py); sent texts are counted here
from the delivery log. Rupee costs are turned into dollars at the administrators' rate.
Prices and their sources: app/platform/prices.py.
"""

from collections import defaultdict
from collections.abc import Hashable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.ai.models import AiTurn, CallUsage
from app.core.errors import NotFoundError
from app.identity.sessions import platform_scope
from app.notifications.models import OutboundMessage
from app.platform.models import PlatformAuditEvent, PlatformSettings
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.platform.prices import DEFAULT_RUPEES_PER_DOLLAR, dollars, text_cost, text_segments
from app.tenants.models import Tenant

MAX_RANGE_DAYS = 366
# A text to a number outside the US and Canada: counted, not priced.
TEXTS_ELSEWHERE = "twilio:texts:other"


class Costs(BaseModel):
    """US dollars by what was paid for, and how much of each was used."""

    ai_usd: float = 0.0
    recognition_usd: float = 0.0
    voice_usd: float = 0.0
    phone_usd: float = 0.0
    texts_usd: float = 0.0
    total_usd: float = 0.0
    # Minutes of caller audio sent to speech recognition (every service together).
    recognition_minutes: float = 0.0
    voice_characters: int = 0
    # Started minutes of calls, as the phone company bills them.
    call_minutes: int = 0
    text_segments: int = 0
    # Price keys used but without a known price, e.g. "twilio:other".
    unpriced: list[str] = Field(default_factory=list)


class TokenTotals(BaseModel):
    replies: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # Of input_tokens, those read from the provider's cache at a lower price.
    cached_tokens: int = 0
    # Input and output tokens of replies in the test chat.
    test_tokens: int = 0
    # US dollars for the model: replies and the quick checks beside them.
    cost_usd: float = 0.0
    costs: Costs = Field(default_factory=Costs)


class ClinicTokens(TokenTotals):
    tenant_id: UUID
    name: str
    last_used_at: datetime | None = None


class DayTokens(TokenTotals):
    day: date


def valid_range(start: date, end: date) -> bool:
    return start <= end and (end - start).days <= MAX_RANGE_DAYS


def _between(column: Any, start: date, end: date) -> tuple[ColumnElement[bool], ...]:
    return (
        column >= datetime.combine(start, time.min, UTC),
        column < datetime.combine(end + timedelta(days=1), time.min, UTC),
    )


def _tokens(key: Any) -> Any:
    tokens = AiTurn.input_tokens + AiTurn.output_tokens
    return select(
        key,
        func.max(AiTurn.created_at),
        func.count(),
        func.coalesce(func.sum(AiTurn.input_tokens), 0),
        func.coalesce(func.sum(AiTurn.output_tokens), 0),
        func.coalesce(func.sum(AiTurn.cached_tokens), 0),
        func.coalesce(func.sum(tokens).filter(AiTurn.channel == "test"), 0),
        func.coalesce(func.sum(AiTurn.cost_usd + AiTurn.checks_cost_usd), 0),
    ).group_by(key)


async def _gather(
    session: AsyncSession,
    start: date,
    end: date,
    *,
    by_day: bool,
    tenant_id: UUID | None = None,
) -> tuple[dict[Hashable, TokenTotals], dict[Hashable, datetime]]:
    """Totals keyed by clinic, or by day for one clinic."""
    rate = await session.scalar(select(PlatformSettings.rupees_per_dollar))
    rupees = float(rate) if rate else DEFAULT_RUPEES_PER_DOLLAR
    found: defaultdict[Hashable, TokenTotals] = defaultdict(TokenTotals)
    last: dict[Hashable, datetime] = {}

    turns_key = cast(AiTurn.created_at, Date) if by_day else AiTurn.tenant_id
    turns = _tokens(turns_key).where(*_between(AiTurn.created_at, start, end))
    if tenant_id is not None:
        turns = turns.where(AiTurn.tenant_id == tenant_id)
    for key, used_at, replies, input_, output, cached, test, cost in await session.execute(turns):
        totals = found[key]
        totals.replies, totals.input_tokens, totals.output_tokens = (
            replies,
            int(input_),
            int(output),
        )
        totals.cached_tokens, totals.test_tokens = int(cached), int(test)
        totals.cost_usd = totals.costs.ai_usd = round(float(cost), 4)
        last[key] = used_at

    usage_key = cast(CallUsage.created_at, Date) if by_day else CallUsage.tenant_id
    calls = (
        select(
            usage_key,
            CallUsage.kind,
            CallUsage.service,
            CallUsage.currency,
            func.sum(CallUsage.units),
            func.coalesce(func.sum(CallUsage.cost), 0),
            func.count().filter(CallUsage.cost.is_(None)),
        )
        .where(*_between(CallUsage.created_at, start, end))
        .group_by(usage_key, CallUsage.kind, CallUsage.service, CallUsage.currency)
    )
    if tenant_id is not None:
        calls = calls.where(CallUsage.tenant_id == tenant_id)
    for key, kind, service, currency, units, cost, unpriced in await session.execute(calls):
        costs = found[key].costs
        amount = dollars(float(cost), currency, rupees)
        if kind == "recognition":
            costs.recognition_usd += amount
            costs.recognition_minutes += float(units) / 60
        elif kind == "voice":
            costs.voice_usd += amount
            costs.voice_characters += int(units)
        else:
            costs.phone_usd += amount
            # Each call has a line and a stream; the line's minutes are the call's.
            if service != "twilio:stream":
                costs.call_minutes += int(units)
        if unpriced and service not in costs.unpriced:
            costs.unpriced.append(service)

    texts_key = cast(OutboundMessage.sent_at, Date) if by_day else OutboundMessage.tenant_id
    sent = select(texts_key, OutboundMessage.recipient, OutboundMessage.body).where(
        OutboundMessage.channel == "sms",
        OutboundMessage.status == "sent",
        *_between(OutboundMessage.sent_at, start, end),
    )
    if tenant_id is not None:
        sent = sent.where(OutboundMessage.tenant_id == tenant_id)
    for key, recipient, body in await session.execute(sent):
        costs = found[key].costs
        segments = text_segments(body)
        costs.text_segments += segments
        cost = text_cost(recipient, segments)
        if cost is None:
            if TEXTS_ELSEWHERE not in costs.unpriced:
                costs.unpriced.append(TEXTS_ELSEWHERE)
        else:
            costs.texts_usd += cost

    for totals in found.values():
        costs = totals.costs
        for field in ("recognition_usd", "voice_usd", "phone_usd", "texts_usd"):
            setattr(costs, field, round(getattr(costs, field), 4))
        costs.recognition_minutes = round(costs.recognition_minutes, 1)
        costs.total_usd = round(
            costs.ai_usd
            + costs.recognition_usd
            + costs.voice_usd
            + costs.phone_usd
            + costs.texts_usd,
            4,
        )
    return found, last


class PlatformUsageService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def clinics(self, context: PlatformContext, start: date, end: date) -> list[ClinicTokens]:
        """Clinics that used anything paid in the range, the costliest first."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            found, last = await _gather(session, start, end, by_day=False)
            listed = await session.execute(
                select(Tenant.id, Tenant.name).where(Tenant.id.in_(list(found)))
            )
            names = {tenant_id: name for tenant_id, name in listed}
            session.add(
                PlatformAuditEvent(
                    user_id=context.user_id, action="usage_viewed", request_id=context.request_id
                )
            )
        rows = [
            ClinicTokens(
                tenant_id=key,
                name=names[key],
                last_used_at=last.get(key),
                **totals.model_dump(),
            )
            for key, totals in found.items()
            if isinstance(key, UUID) and key in names
        ]
        return sorted(
            rows,
            key=lambda row: (
                -row.costs.total_usd,
                -(row.input_tokens + row.output_tokens),
                row.name,
                str(row.tenant_id),
            ),
        )

    async def clinic(
        self, context: PlatformContext, tenant_id: UUID, start: date, end: date
    ) -> list[DayTokens]:
        """One clinic, day by day; days with nothing used are left out."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as session:
            await platform_scope(session, context)
            if await session.get(Tenant, tenant_id) is None:
                raise NotFoundError()
            found, _ = await _gather(session, start, end, by_day=True, tenant_id=tenant_id)
            session.add(
                PlatformAuditEvent(
                    user_id=context.user_id,
                    action="usage_viewed",
                    request_id=context.request_id,
                    tenant_id=tenant_id,
                )
            )
        return sorted(
            (
                DayTokens(day=key, **totals.model_dump())
                for key, totals in found.items()
                if isinstance(key, date)
            ),
            key=lambda row: row.day,
        )
