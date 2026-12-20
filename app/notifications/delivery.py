"""The worker's side of notifications: take one due message and send it.

Email goes through the platform's email server. Texts use the account that owns the sender.
Failed sends are retried with increasing delays before recording the failure.
"""

import asyncio
import logging
import smtplib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.waitlist import offer_sendable
from app.calls.models import PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.core.settings import Settings
from app.events.providers import (
    PermanentProviderError,
    ProviderError,
    RateLimitedProviderError,
    RetryPolicy,
    TransientProviderError,
)
from app.events.store import verify_worker_role
from app.identity.mail import send_smtp
from app.integrations.resolver import TenantIntegrationResolver
from app.notifications.models import OutboundMessage
from app.platform.prices import text_segments
from app.voice.telnyx import TelnyxCredentials
from app.voice.usage import PaidBy, save_usage, text_row

logger = logging.getLogger(__name__)

LEASE_SECONDS = 120
SMS_TIMEOUT_SECONDS = 10
# A reminder that could not go out this long after it was due is no longer useful.
STALE_AFTER = timedelta(hours=6)


class NotConfiguredError(PermanentProviderError):
    """Nothing to send with: no email server, or no phone service for this clinic."""

    code = "not_configured"


@dataclass(frozen=True)
class _Claimed:
    id: UUID
    tenant_id: UUID
    channel: str
    recipient: str
    sender: str | None
    subject: str | None
    body: str
    attempts: int
    lease: UUID
    messaging_service: str | None = None
    via: str = "sms"
    provider: str = "twilio"
    integration_id: UUID | None = None


async def twilio_message_account(session: AsyncSession, row: OutboundMessage) -> UUID | None:
    if row.integration_id or not row.sender:
        return row.integration_id
    # Older Twilio jobs predate the integration_id column. Only the matching sender
    # can supply their account, never the business's new main line.
    return await session.scalar(
        select(PhoneNumber.integration_id).where(
            PhoneNumber.tenant_id == row.tenant_id,
            PhoneNumber.number == row.sender,
            PhoneNumber.telephony_provider == "twilio",
        )
    )


class MessageDelivery:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        resolver: TenantIntegrationResolver,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._sessions, self._settings, self._resolver = sessions, settings, resolver
        self._transport = transport
        self._retry = retry or RetryPolicy(max_attempts=5, base_seconds=30, max_seconds=1800)

    async def _claim(self) -> tuple[bool, _Claimed | None]:
        """(whether a message was taken, the message unless it was settled without sending)."""
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            await verify_worker_role(session)
            row = await session.scalar(
                select(OutboundMessage)
                .where(
                    or_(
                        (OutboundMessage.status == "queued")
                        & (OutboundMessage.available_at <= now),
                        (OutboundMessage.status == "sending") & (OutboundMessage.lease_until < now),
                    )
                )
                .order_by(OutboundMessage.available_at, OutboundMessage.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None:
                return False, None
            if now - row.available_at > STALE_AFTER:
                row.status, row.last_error = "failed", "too_late"
                row.lease_token, row.lease_until = None, None
                return True, None
            if row.kind == "waitlist_offer":
                await set_tenant_scope(session, row.tenant_id)
                if not await offer_sendable(session, row.tenant_id, row.dedupe_key, row.recipient):
                    row.status, row.last_error = "cancelled", "offer_unavailable"
                    row.lease_token, row.lease_until = None, None
                    return True, None
            lease = uuid4()
            row.status, row.lease_token = "sending", lease
            row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
            row.attempts += 1
            return True, _Claimed(
                row.id,
                row.tenant_id,
                row.channel,
                row.recipient,
                row.sender,
                row.subject,
                row.body,
                row.attempts,
                lease,
                row.messaging_service,
                row.via,
                row.telephony_provider,
                await twilio_message_account(session, row)
                if row.channel == "sms" and row.telephony_provider == "twilio"
                else row.integration_id,
            )

    async def _send_email(self, message: _Claimed) -> None:
        if not self._settings.mail_enabled:
            raise NotConfiguredError()
        payload = {"to": message.recipient, "subject": message.subject or "", "body": message.body}
        try:
            await asyncio.to_thread(send_smtp, self._settings, payload, str(message.id))
        except smtplib.SMTPRecipientsRefused:
            raise PermanentProviderError() from None
        except (smtplib.SMTPException, OSError):
            raise TransientProviderError() from None

    async def _twilio(
        self, client: httpx.AsyncClient, message: _Claimed
    ) -> tuple[httpx.Response, PaidBy]:
        connection = (
            await self._resolver.active(message.tenant_id, "telephony")
            if message.integration_id or not message.sender
            else None
        )
        if message.integration_id and (
            connection is None or message.integration_id != connection.integration_id
        ):
            raise NotConfiguredError()
        paid_by: PaidBy = "platform"
        if connection is not None and connection.account_identifier:
            account = connection.account_identifier
            token = connection.secret("auth_token").get_secret_value()
            paid_by = "clinic"
        elif self._settings.platform_twilio:
            account = self._settings.twilio_account_sid
            token = self._settings.twilio_auth_token.get_secret_value()
        else:
            raise NotConfiguredError()
        if not message.sender and not message.messaging_service:
            raise NotConfiguredError()
        # On WhatsApp, the same numbers with Twilio's "whatsapp:" in front.
        prefix = "whatsapp:" if message.via == "whatsapp" else ""
        data = {"To": prefix + message.recipient, "Body": message.body}
        if message.messaging_service and not prefix:
            # Twilio picks the registered sender (a DLT header, a short code) itself.
            data["MessagingServiceSid"] = message.messaging_service
        else:
            data["From"] = prefix + (message.sender or "")
        base = self._settings.telephony_public_base_url
        if base:
            # Twilio says here whether the text reached the phone.
            data["StatusCallback"] = (
                f"{base}/webhooks/v1/twilio/{message.tenant_id}/messages/{message.id}/status"
            )
        response = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{account}/Messages.json",
            data=data,
            auth=httpx.BasicAuth(account, token),
        )
        return response, paid_by

    async def _telnyx(
        self, client: httpx.AsyncClient, message: _Claimed
    ) -> tuple[httpx.Response, PaidBy]:
        account = await TelnyxCredentials.for_line(
            self._settings, self._resolver, message.tenant_id, message.integration_id
        )
        if not account or not message.sender:
            raise NotConfiguredError()
        url = "https://api.telnyx.com/v2/messages"
        data: dict[str, object] = {
            "from": message.sender,
            "to": message.recipient,
            "messaging_profile_id": account.messaging_profile_id,
        }
        if message.via == "whatsapp":
            url += "/whatsapp"
            data["type"] = "WHATSAPP"
            data["whatsapp_message"] = {"type": "text", "text": {"body": message.body}}
        else:
            data["text"] = message.body
        if base := self._settings.telephony_public_base_url:
            data["webhook_url"] = (
                f"{base}/webhooks/v1/telnyx/{message.tenant_id}/messages/{message.id}/status"
            )
        response = await client.post(
            url,
            json=data,
            headers={**account.headers, "Idempotency-Key": str(message.id)},
        )
        return response, "clinic" if account.integration_id else "platform"

    async def _send_sms(self, message: _Claimed) -> tuple[str | None, PaidBy]:
        """Hand a text to the pinned provider and return its ID and the payer."""
        send = {"twilio": self._twilio, "telnyx": self._telnyx}.get(message.provider)
        if send is None:
            raise NotConfiguredError()
        try:
            async with httpx.AsyncClient(
                timeout=SMS_TIMEOUT_SECONDS, follow_redirects=False, transport=self._transport
            ) as client:
                response, paid_by = await send(client, message)
        except httpx.HTTPError:
            raise TransientProviderError() from None
        if response.status_code == 429:
            raise RateLimitedProviderError()
        if response.status_code >= 500 or (
            message.provider == "telnyx" and response.status_code == 409
        ):
            raise TransientProviderError()
        if response.status_code not in {200, 201}:
            # Wrong number, a number that cannot receive texts, or rejected credentials.
            raise PermanentProviderError()
        if message.provider == "telnyx":
            try:
                return str(UUID(response.json()["data"]["id"])), paid_by
            except (ValueError, AttributeError, TypeError, KeyError):
                # Reusing the message ID as the idempotency key makes a retry safe.
                raise TransientProviderError() from None
        try:
            sid = str(response.json().get("sid") or "")
        except (ValueError, AttributeError):
            return None, paid_by
        return (sid[:40] if sid.startswith(("SM", "MM")) else None), paid_by

    async def deliver_one(self) -> bool:
        """Send one due message. False when nothing is waiting."""
        taken, message = await self._claim()
        if message is None:
            return taken
        failure: ProviderError | None = None
        provider_id: str | None = None
        paid_by: PaidBy = "platform"
        try:
            if message.channel == "email":
                await self._send_email(message)
            else:
                provider_id, paid_by = await self._send_sms(message)
        except ProviderError as error:
            failure = error
        except Exception as error:
            logger.error("message_delivery_unexpected", extra={"error_type": type(error).__name__})
            failure = TransientProviderError()
        retry_in = self._retry.delay(message.attempts, failure) if failure else None
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(OutboundMessage)
                .where(
                    OutboundMessage.id == message.id,
                    OutboundMessage.lease_token == message.lease,
                    OutboundMessage.status == "sending",
                )
                .with_for_update()
            )
            if row is None:
                return True
            row.lease_token, row.lease_until = None, None
            if failure is None:
                row.status, row.sent_at, row.last_error = "sent", datetime.now(UTC), None
                # A delivery report may already have set it; it is the same text.
                row.provider_message_id = row.provider_message_id or provider_id
                if message.channel == "sms":
                    # What the text costs, kept like every paid use (the provider's price
                    # replaces the list price once it is known). A row that cannot be
                    # kept never undoes "sent": that would send the text again.
                    try:
                        async with session.begin_nested():
                            await save_usage(
                                session,
                                [
                                    text_row(
                                        message.tenant_id,
                                        "out",
                                        message.recipient,
                                        1
                                        if message.provider == "telnyx"
                                        and message.via == "whatsapp"
                                        else text_segments(message.body),
                                        row.provider_message_id,
                                        paid_by,
                                        provider=message.provider,
                                    )
                                ],
                            )
                    except SQLAlchemyError:
                        logger.warning("text_usage_not_recorded")
            elif retry_in is None:
                row.status, row.last_error = "failed", failure.code
            else:
                row.status, row.last_error = "queued", failure.code
                row.available_at = datetime.now(UTC) + timedelta(seconds=retry_in)
        if failure is not None:
            logger.warning(
                "message_delivery_failed",
                extra={"message_id": str(message.id), "error_code": failure.code},
            )
        return True


# How far along a text is; a report never moves it back (they arrive out of order).
_PROGRESS = {"accepted": 1, "queued": 1, "sending": 2, "sent": 3, "delivered": 4, "read": 4}
_FINAL_FAILURES = {"undelivered", "failed"}


async def record_delivery(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    message_id: UUID,
    provider_message_id: str,
    status: str,
    error_code: str | None,
    *,
    provider: str = "twilio",
) -> None:
    """What the phone service said about one text. A report for a text it does not
    match (another ID), or one older than what is known, changes nothing."""
    from app.core.database.rls import set_tenant_scope

    async with sessions.begin() as session:
        await set_tenant_scope(session, tenant_id)
        row = await session.scalar(
            select(OutboundMessage)
            .where(
                OutboundMessage.tenant_id == tenant_id,
                OutboundMessage.id == message_id,
                OutboundMessage.channel == "sms",
                OutboundMessage.telephony_provider == provider,
            )
            .with_for_update()
        )
        if row is None or row.provider_message_id not in {None, provider_message_id}:
            return
        row.provider_message_id = provider_message_id
        known = row.delivery_status
        if known in _FINAL_FAILURES or known == "delivered":
            return
        if status in _FINAL_FAILURES:
            row.delivery_status, row.status = status, "failed"
            row.last_error = f"carrier_{error_code}"[:40] if error_code else "undelivered"
            logger.warning(
                "message_not_delivered",
                extra={"message_id": str(message_id), "error_code": row.last_error},
            )
        elif _PROGRESS.get(status, 0) > _PROGRESS.get(known or "", 0):
            row.delivery_status = "delivered" if status == "read" else status
            if row.delivery_status == "delivered":
                row.delivered_at = datetime.now(UTC)
