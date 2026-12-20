from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.events import AuditAction
from app.audit.models import AuditEvent
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, require_permission
from app.calls.models import Call, PhoneNumber
from app.calls.numbers import Line, line_for
from app.core.database.rls import set_tenant_scope, verify_runtime_role
from app.core.errors import AuthorizationError, ConflictError, NotFoundError
from app.postcall.models import CallTranscript
from app.postcall.schemas import PostCallInput
from app.settings.schemas import ClinicConfiguration
from app.settings.store import load_settings
from app.tenants.models import Tenant
from app.users.models import User
from app.workflows.intent import add_intent


class CallView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    tenant_id: UUID
    phone_number_id: UUID
    provider_call_id: str
    stream_sid: str | None
    telephony_provider: str = "twilio"
    status: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    received_frames: int
    sent_frames: int
    end_reason: str | None


# A call whose audio has not arrived by then is refused it (start): it never connected.
STREAM_WAIT = timedelta(minutes=5)
# Longer than any call may last (calls.max_duration_minutes is at most 60): a call still
# "active" after this lost its server and was never closed.
LONGEST_CALL = timedelta(minutes=65)


def settled(view: CallView, now: datetime) -> CallView:
    """A call that cannot still be ringing or going on is shown as ended, so it does not
    sit among the live calls for ever (a caller who hung up while it rang, when the phone
    service's notice never reached us; a server that stopped mid-call)."""
    if view.status == "received" and now - view.created_at > STREAM_WAIT:
        return view.model_copy(update={"status": "disconnected", "end_reason": "never_connected"})
    if view.status == "active" and now - (view.started_at or view.created_at) > LONGEST_CALL:
        return view.model_copy(update={"status": "disconnected", "end_reason": "lost"})
    return view


@dataclass(frozen=True)
class CallContext:
    tenant_id: UUID
    call_id: UUID
    provider_call_id: str
    request_id: UUID


@dataclass(frozen=True)
class CallBinding:
    """The provider connection pinned to a call; both None for a platform-account call."""

    integration_id: UUID | None
    credential_version_id: UUID | None
    provider: str = "twilio"
    provider_call_id: str | None = field(default=None, compare=False)


# A transfer rings for 20 seconds; a call that ended longer ago than this cannot come back.
RESUME_WITHIN = timedelta(minutes=3)


async def _line_location(session: AsyncSession, phone: PhoneNumber) -> UUID | None:
    """The location a number serves: its own, or that of its provider."""
    if phone.location_id is not None or phone.provider_id is None:
        return phone.location_id
    from app.providers.models import Provider

    return await session.scalar(
        select(Provider.location_id).where(
            Provider.tenant_id == phone.tenant_id, Provider.id == phone.provider_id
        )
    )


def audit(session: AsyncSession, context: CallContext, action: str) -> None:
    session.add(
        AuditEvent(
            tenant_id=context.tenant_id,
            actor_type="system",
            actor_id=None,
            action=action,
            resource_type="call",
            resource_id=context.call_id,
            request_id=context.request_id,
            call_id=context.call_id,
        )
    )


# What the phone service's stream notice says when it ends a call first.
STREAM_NOTICES = frozenset({"stream_stopped", "stream_error"})


class CallService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def tenant_for_number(self, number: str) -> UUID | None:
        binding = await self.number_binding(number, "twilio")
        return binding[0] if binding else None

    async def number_binding(self, number: str, provider: str) -> tuple[UUID, UUID | None] | None:
        """Untrusted routing hint until the provider signature has been checked."""
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await session.execute(
                text("SELECT set_config('app.inbound_number', :n, true)"), {"n": number}
            )
            row = (
                await session.execute(
                    select(PhoneNumber.tenant_id, PhoneNumber.integration_id).where(
                        PhoneNumber.number == number,
                        PhoneNumber.telephony_provider == provider,
                        PhoneNumber.is_active.is_(True),
                    )
                )
            ).first()
            return (row[0], row[1]) if row else None

    async def binding(self, tenant_id: UUID, call_id: UUID) -> CallBinding | None:
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, tenant_id)
            row = (
                await session.execute(
                    select(
                        Call.integration_id,
                        Call.credential_version_id,
                        Call.telephony_provider,
                        Call.provider_call_id,
                    ).where(Call.tenant_id == tenant_id, Call.id == call_id)
                )
            ).first()
            return CallBinding(row[0], row[1], row[2], row[3]) if row else None

    async def receive(
        self,
        number: str,
        sid: str,
        request_id: UUID,
        binding: CallBinding | None = None,
        caller: str | None = None,
    ) -> CallContext:
        # Only invoked after provider signature and account validation.
        pinned = binding or CallBinding(None, None)
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await session.execute(
                text("SELECT set_config('app.inbound_number', :n, true)"), {"n": number}
            )
            phone = await session.scalar(
                select(PhoneNumber).where(
                    PhoneNumber.number == number, PhoneNumber.is_active.is_(True)
                )
            )
            if phone is None:
                raise NotFoundError()
            # A number proven against one connection is served by that connection only.
            if (
                phone.integration_id != pinned.integration_id
                or phone.telephony_provider != pinned.provider
            ):
                raise AuthorizationError()
            await set_tenant_scope(session, phone.tenant_id)
            await self._active(session, phone.tenant_id, live=True)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:sid, 0))"), {"sid": sid}
            )
            call = await session.scalar(select(Call).where(Call.provider_call_id == sid))
            if call is None:
                # A clinic that switched phone answering off takes no new calls.
                if not (await load_settings(session, phone.tenant_id)).calls.enabled:
                    raise AuthorizationError()
                call = Call(
                    id=uuid4(),
                    tenant_id=phone.tenant_id,
                    phone_number_id=phone.id,
                    # The line's location, so the call is the location's from the start.
                    location_id=await _line_location(session, phone),
                    provider_call_id=sid,
                    telephony_provider=pinned.provider,
                    integration_id=pinned.integration_id,
                    credential_version_id=pinned.credential_version_id,
                    caller_number=caller,
                )
                session.add(call)
                await session.flush()
                audit(
                    session, CallContext(call.tenant_id, call.id, sid, request_id), "call_received"
                )
            elif (
                call.phone_number_id != phone.id
                or call.telephony_provider != pinned.provider
                or call.integration_id != pinned.integration_id
                or call.status != "received"
                or datetime.now(UTC) - call.created_at > STREAM_WAIT
            ):
                raise ConflictError("Call is no longer awaiting a stream")
            return CallContext(call.tenant_id, call.id, sid, request_id)

    async def line(self, context: CallContext) -> Line:
        """Whose line the call came in on: a provider's, a location's or the clinic's."""
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            phone_id = await session.scalar(
                select(Call.phone_number_id).where(
                    Call.tenant_id == context.tenant_id, Call.id == context.call_id
                )
            )
            return await line_for(session, context.tenant_id, phone_id) if phone_id else Line()

    async def settings(self, context: CallContext) -> ClinicConfiguration:
        """The clinic's settings as this call starts; the call keeps them until it ends."""
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            call = await session.scalar(
                select(Call.id).where(
                    Call.tenant_id == context.tenant_id,
                    Call.id == context.call_id,
                    Call.provider_call_id == context.provider_call_id,
                )
            )
            if call is None:
                raise AuthorizationError()
            return await load_settings(session, context.tenant_id)

    async def _active(self, session: AsyncSession, tenant_id: UUID, *, live: bool = False) -> None:
        query = select(Tenant.id).where(Tenant.id == tenant_id, Tenant.is_active.is_(True))
        if live:
            # New calls need explicit activation; a workspace in setup takes none.
            query = query.where(Tenant.service_state == "live")
        if await session.scalar(query) is None:
            raise AuthorizationError()

    async def start(self, context: CallContext, stream_sid: str) -> str | None:
        """Mark the call as connected. Returns the number it came from, when known."""
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            await self._active(session, context.tenant_id)
            call = await self._locked(session, context)
            phone = await session.get(PhoneNumber, call.phone_number_id)
            if (
                call.status != "received"
                or phone is None
                or not phone.is_active
                or datetime.now(UTC) - call.created_at > STREAM_WAIT
            ):
                raise AuthorizationError()
            call.status = "active"
            call.stream_sid = stream_sid
            call.started_at = datetime.now(UTC)
            audit(session, context, "call_started")
            return call.caller_number

    async def resume(self, context: CallContext, stream_sid: str) -> str | None:
        """Reconnect a call whose transfer nobody answered. Only a call that ended a
        moment ago can come back; it is open again until it ends for good."""
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            await self._active(session, context.tenant_id)
            call = await self._locked(session, context)
            phone = await session.get(PhoneNumber, call.phone_number_id)
            if (
                call.status != "completed"
                or call.ended_at is None
                or datetime.now(UTC) - call.ended_at > RESUME_WITHIN
                or phone is None
                or not phone.is_active
            ):
                raise AuthorizationError()
            call.status = "active"
            call.stream_sid = stream_sid
            call.ended_at = None
            call.end_reason = None
            audit(session, context, "call_resumed")
            return call.caller_number

    async def _locked(self, session: AsyncSession, context: CallContext) -> Call:
        call = await session.scalar(
            select(Call)
            .where(
                Call.id == context.call_id,
                Call.tenant_id == context.tenant_id,
                Call.provider_call_id == context.provider_call_id,
            )
            .with_for_update()
        )
        if call is None:
            raise NotFoundError()
        return call

    async def finish(
        self,
        context: CallContext,
        status: str,
        reason: str,
        received: int = 0,
        sent: int = 0,
        *,
        post_call_input: PostCallInput | None = None,
        start_timings: dict[str, int] | None = None,
        from_stream: bool = False,
        expected_stream_id: str | None = None,
    ) -> None:
        """End the call. The first ending stands, except that the call's own stream handler
        (`from_stream`) replaces the phone service's stream notice: that notice often
        arrives first and knows only that the audio stopped, not why (on the dev data, 26
        of 55 calls lost "receptionist_ended" or "human_transfer" to it)."""
        if status not in {"completed", "disconnected", "failed"}:
            raise ValueError("Invalid terminal status")
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            call = await self._locked(session, context)
            # A delayed stop for an earlier stream must not end a resumed call.
            if expected_stream_id and call.stream_sid and expected_stream_id != call.stream_sid:
                return
            # Callback and socket cleanup may race; preserve the first terminal outcome.
            call.received_frames = max(call.received_frames, received)
            call.sent_frames = max(call.sent_frames, sent)
            if start_timings and call.answer_ms is None:
                # The first stream's answer; a stream resumed after a transfer is not it.
                call.start_timings = start_timings
                call.answer_ms = start_timings.get("first_audio_ms")
            if post_call_input is not None:
                await session.execute(
                    insert(CallTranscript)
                    .values(
                        tenant_id=context.tenant_id,
                        call_id=call.id,
                        snapshot=post_call_input.model_dump(mode="json"),
                    )
                    .on_conflict_do_update(
                        index_elements=["tenant_id", "call_id"],
                        set_={"snapshot": post_call_input.model_dump(mode="json")},
                    )
                )
            if call.ended_at is None:
                call.status = status
                call.end_reason = reason
                call.ended_at = datetime.now(UTC)
                audit(session, context, "call_ended")
                add_intent(session, context.tenant_id, "post_call", call.id)
            elif from_stream and call.end_reason in STREAM_NOTICES:
                # When it ended stays; how and why it ended is the stream's to say.
                call.status = status
                call.end_reason = reason

    async def provider_status(
        self,
        number: str,
        sid: str,
        status: str,
        request_id: UUID,
        integration_id: UUID | None = None,
        provider: str = "twilio",
    ) -> None:
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await session.execute(
                text("SELECT set_config('app.inbound_number', :n, true)"), {"n": number}
            )
            # A status for a call that began before the number was released and given
            # to another clinic still belongs to the old row: the call decides.
            call_number = (
                select(Call.phone_number_id).where(Call.provider_call_id == sid).scalar_subquery()
            )
            phone = await session.scalar(
                select(PhoneNumber)
                .where(PhoneNumber.number == number)
                .order_by((PhoneNumber.id == call_number).desc(), PhoneNumber.is_active.desc())
                .limit(1)
            )
            if phone is None:
                raise NotFoundError()
            await set_tenant_scope(session, phone.tenant_id)
            call = await session.scalar(select(Call).where(Call.provider_call_id == sid))
            # The authenticated account must be the one the call was accepted on.
            if (
                call is None
                or call.integration_id != integration_id
                or call.telephony_provider != provider
                or call.phone_number_id != phone.id
            ):
                raise NotFoundError()
            context = CallContext(call.tenant_id, call.id, sid, request_id)
        await self.finish(
            context, "completed" if status == "completed" else "failed", "provider_" + status
        )

    async def list(
        self,
        context: RequestContext,
        limit: int,
        offset: int,
        call_id: UUID | None = None,
        *,
        status: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> list[CallView]:
        require_permission(context, Permission.CALL_READ)
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            await self._active(session, context.tenant_id)
            if context.actor_type == ActorType.PLATFORM_SUPPORT:
                from app.platform.support import validate_support_context

                await validate_support_context(session, context)
            elif (
                await session.scalar(
                    select(User.id).where(
                        User.id == context.actor_id,
                        User.is_active.is_(True),
                    )
                )
                is None
            ):
                raise AuthorizationError()
            query = select(Call).where(Call.tenant_id == context.tenant_id)
            if call_id is not None:
                query = query.where(Call.id == call_id)
            now = datetime.now(UTC)
            ringing = (Call.status == "received") & (Call.created_at > now - STREAM_WAIT)
            going = (Call.status == "active") & (
                func.coalesce(Call.started_at, Call.created_at) > now - LONGEST_CALL
            )
            if status == "received":
                query = query.where(ringing)
            elif status == "active":
                query = query.where(going)
            elif status == "disconnected":
                # Including those shown as ended because they cannot still be going on.
                query = query.where(
                    (Call.status == "disconnected")
                    | ((Call.status.in_(("received", "active"))) & ~ringing & ~going)
                )
            elif status is not None:
                query = query.where(Call.status == status)
            if created_from is not None:
                query = query.where(Call.created_at >= created_from)
            if created_to is not None:
                query = query.where(Call.created_at <= created_to)
            rows = await session.scalars(
                query.order_by(Call.created_at.desc(), Call.id).limit(limit).offset(offset)
            )
            result = [settled(CallView.model_validate(row), now) for row in rows]
            session.add(
                AuditEvent(
                    tenant_id=context.tenant_id,
                    actor_type=context.actor_type,
                    actor_id=context.actor_id,
                    platform_user_id=context.platform_user_id,
                    support_session_id=context.support_session_id,
                    action="calls_viewed",
                    resource_type="call",
                    resource_id=call_id,
                    request_id=context.request_id,
                    call_id=call_id,
                )
            )
            return result

    async def record_safety_event(self, context: CallContext, action: AuditAction) -> None:
        if action not in {
            AuditAction.EMERGENCY_DETECTED,
            AuditAction.HUMAN_TRANSFER_REQUESTED,
            AuditAction.HUMAN_TRANSFER_REDIRECTED,
            AuditAction.HUMAN_TRANSFER_FAILED,
        }:
            raise ValueError("Unsupported safety event")
        async with self.sessions.begin() as session:
            await verify_runtime_role(session)
            await set_tenant_scope(session, context.tenant_id)
            call = await self._locked(session, context)
            if call.status != "active":
                raise AuthorizationError()
            audit(session, context, action.value)
