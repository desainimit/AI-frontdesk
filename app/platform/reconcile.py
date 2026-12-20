"""Reconcile call and text charges with the carrier and track number rental.

Telnyx charges come from signed message events or the call and message resources.
Keep missing prices unknown, including stream and rental rates.

A call leg or a text is first kept at the list price (app/voice/usage.py). A minute or
two later Twilio knows its own price; this worker reads it with the account the use
was made on (the platform's or the clinic's own) and replaces the estimate. A transfer
to staff is a second leg, under the first, and is added the same way. Twilio's figure
covers every country and any discount on the account, so nothing stays unpriced only
because the number is outside the US. Reading prices costs nothing.

Media streams have no price of their own in Twilio's records; they stay at the list
price per started minute (app/platform/prices.py).

Number rental is kept as one row per number per day: Twilio's monthly price for that
kind of number in that country, from its pricing service, divided by the days of the
month. A month of rows adds up to the monthly charge.
"""

import calendar
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any, cast
from uuid import UUID

import httpx
from sqlalchemy import String, and_, exists, func, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import CallUsage
from app.calls.models import PhoneNumber
from app.core.settings import Settings
from app.events.store import verify_worker_role
from app.integrations.resolver import TenantIntegrationResolver
from app.platform.prices import NUMBER_MONTHLY, number_country, number_type, started_minutes
from app.voice.telnyx import TelnyxCredentials
from app.voice.twilio import TwilioCredentials
from app.voice.usage import save_usage, usage_row

logger = logging.getLogger(__name__)

API = "https://api.twilio.com/2010-04-01/Accounts"
PRICING = "https://pricing.twilio.com/v1/PhoneNumbers/Countries"
# After each check that found no price yet, wait this long before the next; then stop.
CHECK_DELAYS = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(hours=24),
    timedelta(hours=72),
)
# A claimed row is checked again after this if the worker stops halfway.
LEASE = timedelta(minutes=5)
FINAL_CALL = {"completed", "busy", "failed", "no-answer", "canceled"}
FINAL_TEXT = {"delivered", "undelivered", "failed", "received", "read", "canceled"}
# Twilio does not charge for a text it never sent.
FREE_TEXT = {"failed", "canceled"}
PRICES_KEPT_SECONDS = 24 * 3600
TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class _Claimed:
    id: UUID
    tenant_id: UUID
    call_id: UUID | None
    kind: str
    ref: str
    paid_by: str
    checks: int
    service: str = ""


@dataclass(frozen=True)
class _Later:
    pass


@dataclass(frozen=True)
class _GiveUp:
    pass


@dataclass(frozen=True)
class _Priced:
    units: float
    cost: float
    currency: str
    legs: list[CallUsage] = field(default_factory=list[CallUsage])


_Outcome = _Later | _GiveUp | _Priced


def _amount(value: object) -> float | None:
    """Twilio writes a charge as a negative decimal string; None until it is known."""
    if value is None or value == "":
        return None
    try:
        return abs(float(cast(str, value)))
    except (TypeError, ValueError):
        return None


def _currency(value: object) -> str | None:
    unit = str(value or "").upper()
    return unit if re.fullmatch(r"[A-Z]{3}", unit) else None


def _seconds(value: object) -> int:
    try:
        return max(int(cast(str, value)), 0)
    except (TypeError, ValueError):
        return 0


class PhoneAccounts:
    """The carrier account a use was made on: the platform's, or the clinic's own."""

    def __init__(self, settings: Settings, resolver: TenantIntegrationResolver) -> None:
        self._settings, self._resolver = settings, resolver

    async def telnyx(self, tenant_id: UUID, paid_by: str) -> TelnyxCredentials | None:
        if paid_by != "clinic":
            return (
                TelnyxCredentials.from_settings(self._settings)
                if self._settings.platform_telnyx
                else None
            )
        connection = await self._resolver.active(tenant_id, "telephony", "telnyx")
        return TelnyxCredentials.from_connection(connection) if connection else None

    async def for_use(self, tenant_id: UUID, paid_by: str) -> TwilioCredentials | None:
        if paid_by != "clinic":
            if not self._settings.platform_twilio:
                return None
            return TwilioCredentials.from_settings(self._settings)
        connection = await self._resolver.active(tenant_id, "telephony")
        if connection is None or not connection.account_identifier:
            return None
        key_sid = connection.secrets.get("api_key_sid")
        return TwilioCredentials(
            account_sid=connection.account_identifier,
            auth_token=connection.secret("auth_token"),
            api_key_sid=key_sid.get_secret_value() if key_sid else None,
            api_key_secret=connection.secrets.get("api_key_secret"),
            integration_id=connection.integration_id,
            version_id=connection.version_id,
        )


class UsageReconciler:
    """Replaces list-price estimates of call legs and texts with Twilio's own price."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        resolver: TenantIntegrationResolver,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._accounts = PhoneAccounts(settings, resolver)
        self._transport, self._clock = transport, clock

    async def _claim(self) -> _Claimed | None:
        now = self._clock()
        async with self._sessions.begin() as session:
            await verify_worker_role(session)
            row = await session.scalar(
                select(CallUsage)
                .where(
                    CallUsage.check_after <= now,
                    CallUsage.source == "estimate",
                    CallUsage.ref.is_not(None),
                    CallUsage.kind.in_(("phone", "text")),
                )
                .order_by(CallUsage.check_after, CallUsage.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None or row.ref is None:
                return None
            row.checks += 1
            row.check_after = now + LEASE
            return _Claimed(
                row.id,
                row.tenant_id,
                row.call_id,
                row.kind,
                row.ref,
                row.paid_by,
                row.checks,
                row.service,
            )

    async def check_one(self) -> bool:
        """Read the carrier price for one use that waits for it. False when none waits."""
        claimed = await self._claim()
        if claimed is None:
            return False
        outcome: _Outcome
        try:
            if claimed.service.startswith("telnyx:"):
                account = await self._accounts.telnyx(claimed.tenant_id, claimed.paid_by)
            else:
                account = await self._accounts.for_use(claimed.tenant_id, claimed.paid_by)
            if account is None:
                # The account it was made on is gone; the estimate is all there is.
                outcome = _GiveUp()
            else:
                async with httpx.AsyncClient(
                    timeout=TIMEOUT_SECONDS, follow_redirects=False, transport=self._transport
                ) as client:
                    if isinstance(account, TelnyxCredentials):
                        outcome = await self._telnyx(client, account, claimed)
                    elif claimed.kind == "phone":
                        outcome = await self._call(client, account, claimed)
                    else:
                        outcome = await self._text(client, account, claimed)
        except (httpx.HTTPError, ValueError):
            outcome = _Later()
        except Exception as error:
            logger.warning("usage_price_unreadable", extra={"error_type": type(error).__name__})
            outcome = _Later()
        await self._settle(claimed, outcome)
        return True

    async def _telnyx(
        self, client: httpx.AsyncClient, account: TelnyxCredentials, claimed: _Claimed
    ) -> _Outcome:
        if claimed.kind == "phone":
            response = await client.get(account.call_url(claimed.ref), headers=account.headers)
            if response.status_code != 200:
                return _Later()
            call = response.json()
            if call.get("sid") != claimed.ref or call.get("status") not in FINAL_CALL:
                return _Later()
            units = started_minutes(_seconds(call.get("duration")))
            amount, unit = _amount(call.get("price")), _currency(call.get("price_unit"))
        else:
            response = await client.get(
                f"https://api.telnyx.com/v2/messages/{UUID(claimed.ref)}", headers=account.headers
            )
            if response.status_code != 200:
                return _Later()
            message = response.json()["data"]
            if message.get("id") != claimed.ref:
                return _Later()
            cost: dict[str, Any] = message.get("cost") or {}
            amount, unit = _amount(cost.get("amount")), _currency(cost.get("currency"))
            units = _seconds(message.get("parts")) or 1
        if amount is None or not 0 <= amount < 100_000_000 or unit is None:
            return _Later()
        return _Priced(float(units), amount, unit)

    async def _call(
        self, client: httpx.AsyncClient, account: TwilioCredentials, claimed: _Claimed
    ) -> _Outcome:
        base = f"{API}/{account.account_sid}"
        response = await client.get(f"{base}/Calls/{claimed.ref}.json", auth=account.rest_auth)
        if response.status_code == 404:
            return _GiveUp()
        if response.status_code != 200:
            return _Later()
        call = cast(dict[str, Any], response.json())
        price, currency = _amount(call.get("price")), _currency(call.get("price_unit"))
        if call.get("status") not in FINAL_CALL or price is None or currency is None:
            return _Later()
        # A transfer to staff is a leg of its own, started under this call.
        children = await client.get(
            f"{base}/Calls.json",
            params={"ParentCallSid": claimed.ref, "PageSize": "50"},
            auth=account.rest_auth,
        )
        if children.status_code != 200:
            return _Later()
        legs: list[CallUsage] = []
        for leg in cast(
            list[dict[str, Any]], cast(dict[str, Any], children.json()).get("calls") or []
        ):
            sid = str(leg.get("sid") or "")
            if not re.fullmatch(r"CA[0-9a-fA-F]{32}", sid):
                continue
            seconds = _seconds(leg.get("duration"))
            leg_price, leg_unit = _amount(leg.get("price")), _currency(leg.get("price_unit"))
            if leg.get("status") not in FINAL_CALL:
                return _Later()
            if leg_price is None or leg_unit is None:
                if seconds == 0:
                    # Nobody answered: Twilio charges nothing for it.
                    continue
                return _Later()
            legs.append(
                usage_row(
                    claimed.tenant_id,
                    claimed.call_id,
                    "phone",
                    "twilio:transfer",
                    float(started_minutes(seconds)),
                    paid_by=claimed.paid_by,
                    source="provider",
                    ref=sid,
                    priced=(leg_price, leg_unit),
                )
            )
        minutes = started_minutes(_seconds(call.get("duration")))
        return _Priced(float(minutes), price, currency, legs)

    async def _text(
        self, client: httpx.AsyncClient, account: TwilioCredentials, claimed: _Claimed
    ) -> _Outcome:
        response = await client.get(
            f"{API}/{account.account_sid}/Messages/{claimed.ref}.json", auth=account.rest_auth
        )
        if response.status_code == 404:
            return _GiveUp()
        if response.status_code != 200:
            return _Later()
        text = cast(dict[str, Any], response.json())
        status = text.get("status")
        segments = float(_seconds(text.get("num_segments")) or 1)
        price, currency = _amount(text.get("price")), _currency(text.get("price_unit"))
        if price is None and status in FREE_TEXT:
            return _Priced(segments, 0.0, currency or "USD")
        if price is None or currency is None:
            return _Later()
        return _Priced(segments, price, currency)

    async def _settle(self, claimed: _Claimed, outcome: _Outcome) -> None:
        now = self._clock()
        async with self._sessions.begin() as session:
            await verify_worker_role(session)
            row = await session.get(CallUsage, claimed.id, with_for_update=True)
            if row is None or row.source != "estimate":
                return
            if isinstance(outcome, _Priced):
                row.units, row.cost, row.currency = (
                    outcome.units,
                    round(outcome.cost, 10),
                    outcome.currency,
                )
                row.source, row.check_after = "provider", None
                await save_usage(session, outcome.legs)
            elif isinstance(outcome, _GiveUp) or claimed.checks > len(CHECK_DELAYS):
                row.check_after = None
            else:
                row.check_after = now + CHECK_DELAYS[claimed.checks - 1]


class NumberRental:
    """One row per rented number per day, at Twilio's monthly price for it."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        resolver: TenantIntegrationResolver,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._sessions = sessions
        self._accounts = PhoneAccounts(settings, resolver)
        self._transport, self._today = transport, today
        self._prices: dict[tuple[str, str], tuple[float, dict[str, float], str]] = {}

    async def _monthly(
        self, account: TwilioCredentials | None, country: str, kind: str
    ) -> tuple[float, str] | None:
        """Twilio's monthly price for this kind of number on this account."""
        if account is not None:
            key = (account.account_sid, country)
            kept = self._prices.get(key)
            if kept is None or kept[0] < monotonic():
                try:
                    async with httpx.AsyncClient(
                        timeout=TIMEOUT_SECONDS, follow_redirects=False, transport=self._transport
                    ) as client:
                        response = await client.get(f"{PRICING}/{country}", auth=account.rest_auth)
                    if response.status_code == 200:
                        body = cast(dict[str, Any], response.json())
                        found: dict[str, float] = {}
                        for item in cast(
                            list[dict[str, Any]], body.get("phone_number_prices") or []
                        ):
                            amount = _amount(item.get("current_price") or item.get("base_price"))
                            if amount is not None:
                                found[str(item.get("number_type") or "")] = amount
                        unit = _currency(body.get("price_unit"))
                        if found and unit:
                            kept = (monotonic() + PRICES_KEPT_SECONDS, found, unit)
                            self._prices[key] = kept
                except (httpx.HTTPError, ValueError):
                    kept = None
            if kept is not None:
                prices, unit = kept[1], kept[2]
                for wanted in (kind, "local", "mobile", "national"):
                    if wanted in prices:
                        return prices[wanted], unit
        return None

    async def charge_one(self) -> bool:
        """Keep today's rental for numbers that have none yet. False when all have it."""
        day = self._today()
        ref = func.concat(sql_cast(PhoneNumber.id, String), ":", day.isoformat())
        async with self._sessions.begin() as session:
            await verify_worker_role(session)
            numbers = (
                await session.execute(
                    select(
                        PhoneNumber.id,
                        PhoneNumber.tenant_id,
                        PhoneNumber.number,
                        PhoneNumber.integration_id,
                        PhoneNumber.telephony_provider,
                    )
                    .where(
                        PhoneNumber.is_active,
                        ~exists().where(
                            and_(
                                CallUsage.tenant_id == PhoneNumber.tenant_id,
                                CallUsage.kind == "number",
                                CallUsage.ref == ref,
                            )
                        ),
                    )
                    .order_by(PhoneNumber.id)
                    .limit(20)
                )
            ).all()
        if not numbers:
            return False
        days = calendar.monthrange(day.year, day.month)[1]
        on = datetime.combine(day, datetime.min.time(), UTC)
        rows: list[CallUsage] = []
        for number_id, tenant_id, number, integration_id, provider in numbers:
            paid_by = "clinic" if integration_id is not None else "platform"
            if provider == "telnyx":
                # The inventory API has no recurring cost for an already owned number.
                rows.append(
                    usage_row(
                        tenant_id,
                        None,
                        "number",
                        "telnyx:number",
                        1.0,
                        paid_by=paid_by,
                        source="estimate",
                        ref=f"{number_id}:{day.isoformat()}",
                        on=on,
                    )
                )
                continue
            country, kind = number_country(number), number_type(number)
            key = f"twilio:number:{country or 'other'}:{kind}"
            try:
                account = await self._accounts.for_use(tenant_id, paid_by)
            except Exception as error:
                # One clinic's unreadable connection must not stop the others' rental:
                # its number is kept at the list price instead.
                logger.warning(
                    "number_account_unreadable", extra={"error_type": type(error).__name__}
                )
                account = None
            monthly = await self._monthly(account, country, kind) if country else None
            source = "provider"
            if monthly is None:
                listed = NUMBER_MONTHLY.get(key)
                monthly = None if listed is None else (listed.amount, listed.currency)
                source = "estimate"
            rows.append(
                usage_row(
                    tenant_id,
                    None,
                    "number",
                    key,
                    1.0,
                    paid_by=paid_by,
                    source=source,
                    ref=f"{number_id}:{day.isoformat()}",
                    priced=None if monthly is None else (monthly[0] / days, monthly[1]),
                    on=on,
                )
            )
        async with self._sessions.begin() as session:
            await verify_worker_role(session)
            await save_usage(session, rows)
        return True
