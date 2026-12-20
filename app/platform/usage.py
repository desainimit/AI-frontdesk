"""What each clinic used of paid services and what it cost, for a platform administrator.

The AI model's tokens and cost come from every reply, the test chat included: those
tokens are billed like any other (`test_tokens` says how many). Calls add speech
recognition, voices and phone minutes (app/voice/usage.py); texts, number rental and
document search are kept the same way. Twilio's own price replaces the list price of
each call leg and text once it is read (app/platform/reconcile.py); `estimated_usd`
says how much of the total still waits for it. Rupee costs are turned into dollars at
the administrators' rate. Prices and their sources: app/platform/prices.py.

Everything a clinic uses is counted, whoever pays. What it used on its own accounts
(its own Twilio, speech or model connection) is priced too, but kept apart in
`clinic_paid_usd`: the platform does not pay it, so it is not in `total_usd`.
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
from app.platform.models import PlatformAuditEvent, PlatformSettings
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.platform.prices import DEFAULT_RUPEES_PER_DOLLAR, dollars
from app.tenants.models import Tenant

MAX_RANGE_DAYS = 366
# The parts of the bill, as Costs names them.
PARTS = ("ai", "recognition", "voice", "phone", "texts", "numbers", "search")
_PART_OF_KIND = {
    "recognition": "recognition",
    "voice": "voice",
    "phone": "phone",
    "text": "texts",
    "number": "numbers",
    "embeddings": "search",
}


class Costs(BaseModel):
    """US dollars the platform pays, by what was paid for, and how much of each was used
    (whoever paid). The clinic's own accounts are in `clinic_paid_usd` and `clinic_paid`."""

    ai_usd: float = 0.0
    recognition_usd: float = 0.0
    voice_usd: float = 0.0
    phone_usd: float = 0.0
    texts_usd: float = 0.0
    numbers_usd: float = 0.0
    search_usd: float = 0.0
    total_usd: float = 0.0
    # Of total_usd, what is still at the list price, waiting for Twilio's own figure.
    estimated_usd: float = 0.0
    # What the clinic's own accounts were charged for its use, by part (keys of PARTS).
    clinic_paid_usd: float = 0.0
    clinic_paid: dict[str, float] = Field(default_factory=dict)
    # Minutes of caller audio sent to speech recognition (every service together).
    recognition_minutes: float = 0.0
    voice_characters: int = 0
    # Started minutes of calls, as the phone company bills them.
    call_minutes: int = 0
    # Started minutes of transfers to staff: a second leg Twilio bills on its own.
    transfer_minutes: int = 0
    text_segments: int = 0
    # Days of number rental (one number for a month is about 30).
    number_days: int = 0
    search_tokens: int = 0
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
    cost = AiTurn.cost_usd + AiTurn.checks_cost_usd
    return select(
        key,
        func.max(AiTurn.created_at),
        func.count().filter(AiTurn.outcome != "summary"),
        func.coalesce(func.sum(AiTurn.input_tokens), 0),
        func.coalesce(func.sum(AiTurn.output_tokens), 0),
        func.coalesce(func.sum(AiTurn.cached_tokens), 0),
        func.coalesce(func.sum(tokens).filter(AiTurn.channel == "test"), 0),
        func.coalesce(func.sum(cost).filter(AiTurn.paid_by == "platform"), 0),
        func.coalesce(func.sum(cost).filter(AiTurn.paid_by == "clinic"), 0),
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
    for key, used_at, replies, input_, output, cached, test, cost, own in await session.execute(
        turns
    ):
        totals = found[key]
        totals.replies, totals.input_tokens, totals.output_tokens = (
            replies,
            int(input_),
            int(output),
        )
        totals.cached_tokens, totals.test_tokens = int(cached), int(test)
        totals.cost_usd = totals.costs.ai_usd = round(float(cost), 4)
        if float(own):
            totals.costs.clinic_paid["ai"] = float(own)
        last[key] = used_at

    usage_key = cast(CallUsage.created_at, Date) if by_day else CallUsage.tenant_id
    calls = (
        select(
            usage_key,
            CallUsage.kind,
            CallUsage.service,
            CallUsage.currency,
            CallUsage.paid_by,
            CallUsage.source,
            func.sum(CallUsage.units),
            func.coalesce(func.sum(CallUsage.cost), 0),
            func.count().filter(CallUsage.cost.is_(None)),
        )
        .where(*_between(CallUsage.created_at, start, end))
        .group_by(
            usage_key,
            CallUsage.kind,
            CallUsage.service,
            CallUsage.currency,
            CallUsage.paid_by,
            CallUsage.source,
        )
    )
    if tenant_id is not None:
        calls = calls.where(CallUsage.tenant_id == tenant_id)
    for (
        key,
        kind,
        service,
        currency,
        paid_by,
        source,
        units,
        cost,
        unpriced,
    ) in await session.execute(calls):
        costs = found[key].costs
        part = _PART_OF_KIND.get(kind)
        if part is None:
            continue
        amount = dollars(float(cost), currency, rupees) if currency in ("USD", "INR") else 0.0
        if currency not in ("USD", "INR") and float(cost):
            # Priced in a currency there is no rate for: counted, shown as unpriced.
            unpriced = 1
        if paid_by == "clinic":
            costs.clinic_paid[part] = costs.clinic_paid.get(part, 0.0) + amount
        else:
            setattr(costs, f"{part}_usd", getattr(costs, f"{part}_usd") + amount)
            if source == "estimate":
                costs.estimated_usd += amount
        if kind == "recognition":
            costs.recognition_minutes += float(units) / 60
        elif kind == "voice":
            costs.voice_characters += int(units)
        elif kind == "phone":
            # Each call has a line and a stream; the line's minutes are the call's.
            if service in {"twilio:transfer", "telnyx:transfer"}:
                costs.transfer_minutes += int(units)
            elif service not in {"twilio:stream", "telnyx:stream"}:
                costs.call_minutes += int(units)
        elif kind == "text":
            costs.text_segments += int(units)
        elif kind == "number":
            costs.number_days += int(units)
        else:
            costs.search_tokens += int(units)
        if unpriced and service not in costs.unpriced:
            costs.unpriced.append(service)

    for totals in found.values():
        costs = totals.costs
        for part in PARTS[1:]:
            setattr(costs, f"{part}_usd", round(getattr(costs, f"{part}_usd"), 4))
        costs.recognition_minutes = round(costs.recognition_minutes, 1)
        costs.total_usd = round(sum(getattr(costs, f"{part}_usd") for part in PARTS), 4)
        costs.estimated_usd = round(costs.estimated_usd, 4)
        costs.clinic_paid = {part: round(value, 4) for part, value in costs.clinic_paid.items()}
        costs.clinic_paid_usd = round(sum(costs.clinic_paid.values()), 4)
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
