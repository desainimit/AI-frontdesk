import asyncio
import inspect
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from typing import Any, Literal
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import (
    APIRouter,
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from app.ai.catalog import VOICE_TOOLS
from app.ai.consent import ConsentReader
from app.ai.engine import Engine
from app.ai.identity import ContactIdentity
from app.ai.llm.base import LLMProvider
from app.ai.llm.factory import ModelSet, open_models, platform_models
from app.ai.llm.gateway import (
    FIRST_WORDS_SECONDS,
    ModelGateway,
    TurnLimits,
    breaker_for,
)
from app.ai.memory import CallerHistory
from app.ai.session import Session
from app.ai.tools.toolbox import build_tools
from app.ai.wording import spoken
from app.api.telnyx_messages import router as telnyx_messages
from app.api.tenancy import Context, Cursor, DatabaseDependency, Limit, Since, Until
from app.calls.access import CallPatientAccess, IssuePatientAccess, PatientAccessCode
from app.calls.numbers import Line
from app.calls.service import (
    CallBinding,
    CallContext,
    CallService,
    CallView,
)
from app.conversation import ConversationStateManager, build_conversation_store
from app.conversation.locales import LanguagePolicy
from app.conversation.state import CallStatus, ConversationState, SafetyDecision
from app.conversation.store import ConversationStateStore
from app.core.database.pages import Page, decode_cursor, page
from app.core.database.rls import set_tenant_scope
from app.core.database.session import Database
from app.core.drain import DRAIN
from app.core.errors import ApplicationError, NotFoundError
from app.core.security.rate_limit import enforce_rate_limit
from app.core.settings import Settings
from app.integrations.resolver import (
    IntegrationUnavailableError,
    ResolvedIntegration,
    TenantIntegrationResolver,
)
from app.knowledge.digest import clinic_knowledge, quick_lookup
from app.languages import family, known
from app.languages import language as registry_language
from app.notifications.delivery import record_delivery, twilio_message_account
from app.notifications.inbound import E164, TEXTS_PER_SENDER_PER_MINUTE, receive_text
from app.notifications.models import OutboundMessage
from app.postcall.schemas import PostCallInput
from app.safety.classifier import LLMSafetyClassifier
from app.safety.engine import SafetyEngine
from app.safety.handover_messages import handover_message
from app.safety.numbers import clinic_country
from app.safety.transfer import whisper_twiml
from app.settings.schemas import ClinicConfiguration
from app.tickets.service import open_ticket
from app.voice.circuit import CircuitRegistry
from app.voice.factory import (
    follows_caller_language,
    platform_stt,
    platform_tts,
    stt_from_connection,
    tts_from_connection,
    validate_voices,
)
from app.voice.keyterms import KnownCaller, clinic_directory
from app.voice.metrics import VoiceMetrics
from app.voice.opening import opening
from app.voice.phrases import MemoryPhraseCache, PhraseCache
from app.voice.pipeline import PhraseStore, VoicePipeline
from app.voice.prepare import CallPrep, CallPreparations
from app.voice.processors.interruption import InterruptionConfig
from app.voice.receptionist import CallReceptionist
from app.voice.stt.base import SpeechToTextProvider
from app.voice.telephony import CallProvider
from app.voice.telnyx import CALL_ID, TelnyxCredentials
from app.voice.tts.base import TextToSpeechProvider, TTSError
from app.voice.twilio import (
    TwilioCredentials,
    decode_audio,
    matching_credentials,
    parse_message,
)
from app.voice.usage import (
    FIRST_CHECK_AFTER,
    record_call_usage,
    record_line,
    record_usage,
    start_metering,
    usage_row,
)

# Twilio's mark on a WhatsApp number ("whatsapp:+919812345678").
WHATSAPP = "whatsapp:"

router = APIRouter(tags=["telephony"])
router.include_router(telnyx_messages)
logger = logging.getLogger(__name__)

WEBHOOK_REQUESTS_PER_CALL_PER_MINUTE = 60
# A stream with no audio for this long is closed; a call never runs longer than the cap.
IDLE_SECONDS = 30
MAX_CALL_SECONDS = 600
CONVERSATION_TTL_SECONDS = 3600
# How long the stream waits for what the webhook started reading; then it reads itself.
PREPARATION_WAIT_SECONDS = 2.0


@router.get("/api/v1/calls")
async def list_calls(
    context: Context,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    status: Literal["received", "active", "completed", "disconnected", "failed"] | None = None,
    created_from: Since = None,
    created_to: Until = None,
) -> Page[CallView]:
    offset = decode_cursor(cursor)
    rows = await CallService(database.session_factory).list(
        context,
        limit + 1,
        offset,
        status=status,
        created_from=created_from,
        created_to=created_to,
    )
    return page(rows, limit, offset)


@router.get("/api/v1/calls/{call_id}")
async def get_call(call_id: UUID, context: Context, database: DatabaseDependency) -> CallView:
    rows = await CallService(database.session_factory).list(context, 1, 0, call_id)
    if not rows:
        raise NotFoundError()
    return rows[0]


@router.post("/api/v1/calls/{call_id}/patient-access", status_code=201)
async def issue_patient_access(
    call_id: UUID, command: IssuePatientAccess, context: Context, database: DatabaseDependency
) -> PatientAccessCode:
    return await CallPatientAccess(database.session_factory).issue(context, call_id, command)


def tenant_resolver(app: FastAPI) -> TenantIntegrationResolver | None:
    """The connection resolver; absent only when the app runs without a real database."""
    resolver = getattr(app.state, "integration_resolver", None)
    return resolver if isinstance(resolver, TenantIntegrationResolver) else None


def turn_limits(app: FastAPI) -> TurnLimits:
    limits = getattr(app.state, "turn_limits", None)
    if not isinstance(limits, TurnLimits):
        limits = app.state.turn_limits = TurnLimits()
    return limits


def circuit_registry(app: FastAPI) -> CircuitRegistry:
    registry = getattr(app.state, "voice_circuits", None)
    if not isinstance(registry, CircuitRegistry):
        registry = CircuitRegistry()
        app.state.voice_circuits = registry
    return registry


def twilio_credentials(connection: ResolvedIntegration) -> TwilioCredentials:
    key_sid = connection.secrets.get("api_key_sid")
    return TwilioCredentials(
        account_sid=connection.account_identifier or "",
        auth_token=connection.secret("auth_token"),
        api_key_sid=key_sid.get_secret_value() if key_sid else None,
        api_key_secret=connection.secrets.get("api_key_secret"),
        integration_id=connection.integration_id,
        version_id=connection.version_id,
    )


async def tenant_candidates(
    app: FastAPI, tenant_id: UUID | None, *, fresh: bool = False, platform_line: bool = False
) -> list[TwilioCredentials]:
    """A platform line keeps the platform credentials even when the business adds its own."""
    settings: Settings = app.state.settings
    platform = [TwilioCredentials.from_settings(settings)] if settings.platform_twilio else []
    resolver = tenant_resolver(app)
    if resolver is None or platform_line:
        return platform
    if tenant_id is None:
        return []
    connection = await resolver.active(tenant_id, "telephony", fresh=fresh)
    return [twilio_credentials(connection)] if connection is not None else platform


async def call_candidates(
    app: FastAPI, service: CallService, tenant_id: UUID, call_id: UUID
) -> list[TwilioCredentials]:
    """Accounts allowed to continue an existing call: only the one pinned to it."""
    settings: Settings = app.state.settings
    platform = [TwilioCredentials.from_settings(settings)] if settings.platform_twilio else []
    resolver = tenant_resolver(app)
    if resolver is None:
        return platform
    binding = await service.binding(tenant_id, call_id)
    if binding is None or binding.provider != "twilio":
        return []
    if binding.integration_id is None or binding.credential_version_id is None:
        return platform  # The call was opened on the platform account.
    return [
        twilio_credentials(connection)
        for connection in await resolver.for_call(
            tenant_id, binding.integration_id, binding.credential_version_id
        )
    ]


async def read_form(request: Request) -> dict[str, str]:
    """Parse an unauthenticated webhook body. Nothing here is trusted yet."""
    settings: Settings = request.app.state.settings
    if not settings.telephony_ready:
        raise HTTPException(503, "Telephony is not configured")
    if tenant_resolver(request.app) is not None:
        # Choosing a candidate account needs a lookup before the signature can be
        # checked, so unauthenticated senders are bounded first.
        await enforce_rate_limit(
            request.app.state.resources.redis,
            enabled=request.app.state.rate_limits,
            scope="twilio_unverified",
            identity=request.client.host if request.client else "unknown",
            limit=WEBHOOK_REQUESTS_PER_CALL_PER_MINUTE * 20,
        )
    if request.url.query or request.headers.get("content-type", "").split(";")[0] != (
        "application/x-www-form-urlencoded"
    ):
        raise HTTPException(400, "Invalid webhook format")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 16384:
            raise HTTPException(413, "Webhook is too large")
    try:
        pairs = parse_qsl(
            body.decode("utf-8"), keep_blank_values=True, max_num_fields=100, strict_parsing=True
        )
    except (UnicodeError, ValueError):
        raise HTTPException(400, "Invalid webhook format") from None
    params = dict(pairs)
    if len(params) != len(pairs):
        raise HTTPException(400, "Duplicate webhook fields")
    if request.url.path.startswith("/webhooks/v1/telnyx/"):
        request.state.texml_body = bytes(body)
    return params


async def telnyx_candidates(
    app: FastAPI, service: CallService, tenant_id: UUID, call_id: UUID
) -> list[TelnyxCredentials]:
    binding = await service.binding(tenant_id, call_id)
    if not binding or binding.provider != "telnyx" or not binding.provider_call_id:
        return []
    settings: Settings = app.state.settings
    accounts: list[TelnyxCredentials] = []
    if binding.integration_id is None:
        if settings.platform_telnyx:
            accounts.append(TelnyxCredentials.from_settings(settings))
    elif binding.credential_version_id and (resolver := tenant_resolver(app)):
        accounts = [
            TelnyxCredentials.from_connection(item)
            for item in await resolver.for_call(
                tenant_id, binding.integration_id, binding.credential_version_id
            )
        ]
    return [replace(account, bound_sid=binding.provider_call_id) for account in accounts]


async def verify_texml(
    request: Request,
    params: dict[str, str],
    candidates: list[TelnyxCredentials],
) -> TelnyxCredentials:
    sid = params.get("CallSid", "")
    for account in candidates:
        if not account.valid_signature(request.headers, request.state.texml_body):
            continue
        if (
            not CALL_ID.fullmatch(sid)
            or params.get("AccountSid", "").lower() != account.account_id.lower()
            or params.get("ConnectionId", account.texml_application_id)
            != account.texml_application_id
        ):
            break
        await enforce_rate_limit(
            request.app.state.resources.redis,
            enabled=request.app.state.rate_limits,
            scope="telnyx_webhook",
            identity=f"{account.account_id}:{sid}",
            limit=WEBHOOK_REQUESTS_PER_CALL_PER_MINUTE,
        )
        return account
    raise HTTPException(403, "Invalid provider signature or account")


async def verified_call(
    request: Request, service: CallService, tenant_id: UUID, call_id: UUID, params: dict[str, str]
) -> CallProvider:
    if hasattr(request.state, "texml_body"):
        account = await verify_texml(
            request, params, await telnyx_candidates(request.app, service, tenant_id, call_id)
        )
        # Ed25519 covers the form, not the callback path. Bind every action to its call.
        whisper = request.url.path.endswith("/whisper")
        if account.bound_sid != params.get("ParentCallSid" if whisper else "CallSid"):
            raise HTTPException(403, "Invalid call binding")
        if request.url.path.endswith("/transfer-result") and "DialCallStatus" not in params:
            raise HTTPException(400, "Missing transfer result")
        return account
    return await authenticate_form(
        request, params, await call_candidates(request.app, service, tenant_id, call_id)
    )


async def authenticate_form(
    request: Request,
    params: dict[str, str],
    candidates: list[TwilioCredentials],
    *,
    text: bool = False,
) -> TwilioCredentials:
    """Verify the signature and account against the candidates. The tenant selected to
    find those candidates is established only when this succeeds."""
    settings: Settings = request.app.state.settings
    credentials = matching_credentials(
        settings,
        candidates,
        request.url.path,
        request.headers.get("x-twilio-signature", ""),
        params,
    )
    if credentials is None:
        raise HTTPException(403, "Invalid provider signature")
    if params.get("AccountSid") != credentials.account_sid:
        raise HTTPException(403, "Invalid provider account")
    if text:
        if not re.fullmatch(r"[SM]M[0-9a-fA-F]{32}", params.get("MessageSid", "")):
            raise HTTPException(400, "Invalid message identifier")
        # One sender cannot flood a clinic's thread, however many messages they send.
        subject, limit = params.get("From", ""), TEXTS_PER_SENDER_PER_MINUTE
    else:
        if not re.fullmatch(r"CA[0-9a-fA-F]{32}", params.get("CallSid", "")):
            raise HTTPException(400, "Invalid call identifier")
        subject, limit = params["CallSid"], WEBHOOK_REQUESTS_PER_CALL_PER_MINUTE
    await enforce_rate_limit(
        request.app.state.resources.redis,
        enabled=request.app.state.rate_limits,
        scope="twilio_text" if text else "twilio_webhook",
        identity=f"{params['AccountSid']}:{subject}",
        limit=limit,
    )
    return credentials


async def authenticate_for_number(
    request: Request, service: CallService, params: dict[str, str], *, text: bool = False
) -> CallProvider:
    """Authenticate a webhook routed by destination number."""
    app: FastAPI = request.app
    if hasattr(request.state, "texml_body"):
        destination = params.get("To", "")
        if not re.fullmatch(E164, destination):
            raise HTTPException(400, "Invalid destination")
        binding = await service.number_binding(destination, "telnyx")
        if binding is None:
            raise HTTPException(403, "Invalid provider account")
        account = await TelnyxCredentials.for_line(
            app.state.settings, tenant_resolver(app), *binding
        )
        if account is None:
            raise HTTPException(403, "Invalid provider account")
        return await verify_texml(request, params, [account])
    tenant_id: UUID | None = None
    platform_line = False
    number = params.get("To", "").removeprefix(WHATSAPP)
    if tenant_resolver(app) is not None and re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
        binding = await service.number_binding(number, "twilio")
        if binding:
            tenant_id = binding[0]
            platform_line = binding[1] is None
    try:
        return await authenticate_form(
            request,
            params,
            await tenant_candidates(app, tenant_id, platform_line=platform_line),
            text=text,
        )
    except HTTPException as error:
        if error.status_code != 403 or tenant_id is None:
            raise
    # A credential rotated on another replica may not be in this process's cache yet.
    return await authenticate_form(
        request,
        params,
        await tenant_candidates(app, tenant_id, fresh=True, platform_line=platform_line),
        text=text,
    )


@router.post("/webhooks/v1/telnyx/incoming", response_class=Response)
@router.post("/webhooks/v1/twilio/incoming", response_class=Response)
async def incoming(request: Request, database: DatabaseDependency) -> Response:
    params = await read_form(request)
    service = CallService(database.session_factory)
    credentials = await authenticate_for_number(request, service, params)
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", params.get("To", "")):
        raise HTTPException(400, "Invalid destination")
    if credentials.provider == "telnyx" and (
        "ConnectionId" not in params
        or "StreamEvent" in params
        or "DialCallStatus" in params
        or params.get("CallStatus", "in-progress") not in {"ringing", "in-progress", "initiated"}
    ):
        raise HTTPException(400, "Invalid inbound call")
    caller = params.get("From", "")
    caller_number = caller if re.fullmatch(r"\+[1-9][0-9]{7,14}", caller) else None
    context = await service.receive(
        params["To"],
        params["CallSid"],
        UUID(request.state.request_id),
        CallBinding(credentials.integration_id, credentials.version_id, credentials.provider),
        # A withheld or malformed caller ID is simply not kept.
        caller_number,
    )
    # Read while the phone service opens the call's audio, about a second from now.
    call_preparations(request.app).start(
        context.call_id, lambda: prepare_call(request.app, service, context, caller_number)
    )
    return Response(
        credentials.instructions(request.app.state.settings, context),
        media_type="application/xml",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/webhooks/v1/twilio/sms", response_class=Response)
async def incoming_text(request: Request, database: DatabaseDependency) -> Response:
    """A text message to one of a clinic's numbers. It is kept at once; the reply is
    written afterwards and sent like any other message."""
    params = await read_form(request)
    service = CallService(database.session_factory)
    credentials = await authenticate_for_number(request, service, params, text=True)
    to, sender = params.get("To", ""), params.get("From", "")
    # A WhatsApp message to the clinic's WhatsApp sender: the same numbers, prefixed.
    via: Literal["sms", "whatsapp"] = (
        "whatsapp" if to.startswith(WHATSAPP) and sender.startswith(WHATSAPP) else "sms"
    )
    to, sender = to.removeprefix(WHATSAPP), sender.removeprefix(WHATSAPP)
    if not re.fullmatch(E164, to) or not re.fullmatch(E164, sender):
        raise HTTPException(400, "Invalid number")
    binding = await service.number_binding(to, "twilio")
    if binding is None:
        raise HTTPException(404, "Unknown number")
    tenant_id, integration_id = binding
    if credentials.integration_id != integration_id:
        raise HTTPException(403, "Invalid provider account")
    segments = params.get("NumSegments", "")
    await receive_text(
        request.app,
        database,
        tenant_id,
        to,
        sender,
        params.get("Body", ""),
        params["MessageSid"],
        via,
        provider="twilio",
        integration_id=credentials.integration_id,
        segments=int(segments) if segments.isdigit() else None,
    )
    # Nothing is said in the response itself.
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
        media_type="application/xml",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/webhooks/v1/twilio/{tenant_id}/messages/{message_id}/status", status_code=204)
async def text_status(
    tenant_id: UUID, message_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    """Twilio's report on whether a text reached the phone. Signed by the clinic's own
    account or the platform's; anything else is refused."""
    params = await read_form(request)
    async with database.session_factory.begin() as session:
        await set_tenant_scope(session, tenant_id)
        row = await session.scalar(
            select(OutboundMessage)
            .options(
                load_only(
                    OutboundMessage.tenant_id,
                    OutboundMessage.sender,
                    OutboundMessage.integration_id,
                )
            )
            .where(
                OutboundMessage.id == message_id,
                OutboundMessage.tenant_id == tenant_id,
                OutboundMessage.channel == "sms",
                OutboundMessage.telephony_provider == "twilio",
            )
        )
        if row is None:
            raise HTTPException(403, "Invalid message binding")
        account_id = await twilio_message_account(session, row)
    credentials = await authenticate_form(
        request,
        params,
        await tenant_candidates(request.app, tenant_id, platform_line=account_id is None),
        text=True,
    )
    if credentials.integration_id != account_id:
        raise HTTPException(403, "Invalid provider account")
    status = params.get("MessageStatus", "")
    if status not in {
        "accepted",
        "queued",
        "sending",
        "sent",
        "delivered",
        "read",
        "undelivered",
        "failed",
    }:
        # Statuses Twilio adds later are acknowledged and ignored.
        return Response(status_code=204)
    error = params.get("ErrorCode", "")
    await record_delivery(
        database.session_factory,
        tenant_id,
        message_id,
        params["MessageSid"],
        status,
        error if error.isdigit() else None,
    )
    return Response(status_code=204)


@router.post("/webhooks/v1/telnyx/{tenant_id}/{call_id}/status", status_code=204)
@router.post("/webhooks/v1/twilio/{tenant_id}/{call_id}/status", status_code=204)
async def stream_status(
    tenant_id: UUID, call_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    params = await read_form(request)
    service = CallService(database.session_factory)
    account = await verified_call(request, service, tenant_id, call_id, params)
    stream_id = params.get("StreamSid") if account.provider == "telnyx" else None
    if account.provider == "telnyx" and not stream_id:
        raise HTTPException(400, "Missing stream identifier")
    event = params.get("StreamEvent")
    if event not in {"stream-started", "stream-stopped", "stream-error"}:
        raise HTTPException(400, "Invalid stream event")
    if event != "stream-started":
        await service.finish(
            CallContext(tenant_id, call_id, params["CallSid"], UUID(request.state.request_id)),
            "failed" if event == "stream-error" else "completed",
            # Spelled like every other ending ("stream_stopped"), not as Twilio does.
            event.replace("-", "_"),
            expected_stream_id=stream_id,
        )
    return Response(status_code=204)


def whisper_line(state: ConversationState | None) -> str:
    """What staff hear when they pick up a transferred call, before it is put through."""
    if state is None:
        return "A caller from the receptionist. Connecting now."
    safety = state.safety_state
    for_whom = f" for {safety.transfer_target}" if safety.transfer_target else ""
    note = (safety.handoff_note or state.last_caller_utterance or "").strip()
    # The staff greeting is in English; a request in another script is in the ticket.
    about = (
        f" They said: {note[:160]}."
        if note and note.isascii()
        else " Their request is in the ticket."
    )
    return f"A caller from the receptionist{for_whom}.{about} Connecting now."


def conversation_store_for(app: FastAPI, settings: Settings) -> ConversationStateStore:
    redis = getattr(getattr(app.state, "resources", None), "redis", None)
    return app.state.conversation_store or build_conversation_store(settings, redis)


@router.post("/webhooks/v1/telnyx/{tenant_id}/{call_id}/whisper", response_class=Response)
@router.post("/webhooks/v1/twilio/{tenant_id}/{call_id}/whisper", response_class=Response)
async def transfer_whisper(
    tenant_id: UUID, call_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    """Played to the staff member who answers a transfer; the caller hears ringing."""
    params = await read_form(request)
    service = CallService(database.session_factory)
    await verified_call(request, service, tenant_id, call_id, params)
    settings: Settings = request.app.state.settings
    state = await conversation_store_for(request.app, settings).get(tenant_id, call_id)
    return Response(
        whisper_twiml(whisper_line(state)),
        media_type="application/xml",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/webhooks/v1/telnyx/{tenant_id}/{call_id}/transfer-result", response_class=Response)
@router.post("/webhooks/v1/twilio/{tenant_id}/{call_id}/transfer-result", response_class=Response)
async def transfer_result(
    tenant_id: UUID, call_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    """How a transfer ended. Answered: the call is over. Not answered: the caller comes
    back to the receptionist, which already left the request with the team."""
    params = await read_form(request)
    service = CallService(database.session_factory)
    credentials = await verified_call(request, service, tenant_id, call_id, params)
    settings: Settings = request.app.state.settings
    status = params.get("DialCallStatus", "")
    headers = {"Cache-Control": "no-store"}
    if credentials.provider == "telnyx" and status == "completed":
        leg = params.get("DialCallSid", "")
        duration = params.get("DialCallDuration", "")
        if (
            CALL_ID.fullmatch(leg)
            and leg != params["CallSid"]
            and re.fullmatch("[0-9]{1,6}", duration)
        ):
            await record_usage(
                service.sessions,
                tenant_id,
                [
                    usage_row(
                        tenant_id,
                        call_id,
                        "phone",
                        "telnyx:transfer",
                        float((int(duration) + 59) // 60),
                        paid_by="clinic" if credentials.integration_id else "platform",
                        source="estimate",
                        ref=leg,
                        check_after=datetime.now(UTC) + FIRST_CHECK_AFTER,
                    )
                ],
            )
    if status == "completed":
        return Response(
            '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            media_type="application/xml",
            headers=headers,
        )
    store = conversation_store_for(request.app, settings)
    state = await store.get(tenant_id, call_id)
    if (
        state is None
        or not state.safety_state.transfer_confirmed
        or (state.safety_state.transfer_returned)
    ):
        return Response(
            whisper_twiml(
                "Sorry, nobody could take your call. The team has your request and will "
                "call you back. Goodbye."
            ).replace("</Response>", "<Hangup /></Response>"),
            media_type="application/xml",
            headers=headers,
        )
    state.safety_state.transfer_returned = True
    await store.save(state, CONVERSATION_TTL_SECONDS)
    context = CallContext(tenant_id, call_id, params["CallSid"], UUID(request.state.request_id))
    return Response(
        credentials.instructions(settings, context, resume=True),
        media_type="application/xml",
        headers=headers,
    )


@router.post("/webhooks/v1/telnyx/status", status_code=204)
@router.post("/webhooks/v1/twilio/status", status_code=204)
async def call_status(request: Request, database: DatabaseDependency) -> Response:
    params = await read_form(request)
    service = CallService(database.session_factory)
    credentials = await authenticate_for_number(request, service, params)
    status = params.get("CallStatus", "")
    if credentials.provider == "telnyx":
        status = {"initiated": "queued", "answered": "in-progress", "cancelled": "canceled"}.get(
            status, status
        )
        if status == "completed" and params.get("ErrorCode"):
            status = "failed"
    if status not in {
        "queued",
        "ringing",
        "in-progress",
        "completed",
        "busy",
        "failed",
        "no-answer",
        "canceled",
    }:
        raise HTTPException(400, "Invalid call status")
    if status == "completed" and re.fullmatch("[0-9]{1,6}", params.get("CallDuration", "")):
        # The carrier's own length of the call: what its line is billed by.
        target = await service.number_binding(params.get("To", ""), credentials.provider)
        if target is not None and target[1] == credentials.integration_id:
            tenant_id = target[0]
            await record_line(
                service.sessions,
                tenant_id,
                params.get("To", ""),
                params["CallSid"],
                float(params["CallDuration"]),
                "clinic" if credentials.integration_id else "platform",
                credentials.provider,
            )
    if status in {"completed", "busy", "failed", "no-answer", "canceled"}:
        try:
            await service.provider_status(
                params.get("To", ""),
                params["CallSid"],
                status,
                UUID(request.state.request_id),
                credentials.integration_id,
                credentials.provider,
            )
        except NotFoundError:
            # A call this service never answered (the number pointed elsewhere, or the
            # call ended before it reached us): nothing to finish. Answering 404 would
            # only fill the Twilio console with warnings.
            logger.warning("status_for_unknown_call", extra={"call_status": status})
    return Response(status_code=204)


@dataclass
class CallProviders:
    """Speech and model providers for one call: the tenant's own connection for each,
    otherwise the platform account."""

    stt_connection: ResolvedIntegration | None
    tts: TextToSpeechProvider
    # The call model, the quick checks and the backup, on one model account.
    models: ModelSet
    multilingual: bool
    # The voice is on the clinic's own account.
    own_voice: bool = False

    def speech_to_text(
        self,
        app: FastAPI,
        settings: Settings,
        speech_locale: Callable[[], str],
        language_policy: LanguagePolicy | None = None,
        keyterms: tuple[str, ...] = (),
    ) -> SpeechToTextProvider:
        locale = speech_locale if self.multilingual else None
        if self.stt_connection is not None:
            return stt_from_connection(
                settings, self.stt_connection, locale, language_policy, keyterms
            )
        provider = app.state.stt_provider or platform_stt(
            settings, locale, language_policy, keyterms
        )
        if provider is None:
            raise IntegrationUnavailableError()
        return provider


async def resolve_call_providers(
    app: FastAPI,
    settings: Settings,
    tenant_id: UUID,
    language_policy: LanguagePolicy | None = None,
    country: str | None = None,
) -> CallProviders:
    """Every provider this call needs, checked before the caller hears anything.

    A missing provider fails the call; nothing falls back to a test or echo mode.
    """
    resolver = tenant_resolver(app)
    stt_connection = tts_connection = llm_connection = None
    if resolver is not None:
        stt_connection = await resolver.active(tenant_id, "stt")
        tts_connection = await resolver.active(tenant_id, "tts")
        llm_connection = await resolver.active(tenant_id, "llm")
    if language_policy is not None:
        validate_voices(settings, language_policy, stt_connection, tts_connection)
    if stt_connection is None and app.state.stt_provider is None and platform_stt(settings) is None:
        raise IntegrationUnavailableError()
    tts: TextToSpeechProvider | None = (
        tts_from_connection(settings, tts_connection, country)
        if tts_connection is not None
        else app.state.tts_provider or platform_tts(settings, country)
    )
    if tts is None:
        raise IntegrationUnavailableError()
    substitute: LLMProvider | None = app.state.llm_provider
    models: ModelSet | None
    if llm_connection is not None:
        models = open_models(
            llm_connection.provider,
            llm_connection.secret("api_key"),
            dict(llm_connection.config),
            str(llm_connection.integration_id),
            standby_key=llm_connection.secrets.get("standby_api_key"),
            voice=True,
        )
    elif substitute is not None:
        models = ModelSet(substitute, substitute, substitute, "platform", owned_by_caller=True)
    else:
        models = platform_models(settings, voice=True)
    if models is None:
        raise IntegrationUnavailableError()
    return CallProviders(
        stt_connection,
        tts,
        models,
        follows_caller_language(settings, stt_connection),
        own_voice=tts_connection is not None,
    )


async def _dialled_line(service: CallService, context: CallContext) -> Line:
    """Whose line was dialled; the clinic's own when that cannot be read, so a slow or
    failed lookup never costs the caller their call."""
    try:
        async with asyncio.timeout(1.5):
            return await service.line(context)
    except Exception:
        logger.warning("dialled_line_unavailable", extra={"call_id": str(context.call_id)})
        return Line()


def _line_for_model(line: Line) -> dict[str, str] | None:
    """The dialled line as the receptionist is told it; None for the clinic's own."""
    told = {
        key: value
        for key, value in (("provider", line.provider_name), ("location", line.location_name))
        if value
    }
    return told or None


async def caller_name(
    receptionist: CallReceptionist, identity: ContactIdentity, history: CallerHistory
) -> str | None:
    """The first name to greet a returning caller by, when their number belongs to one
    patient and the clinic remembers callers. Never holds the greeting up for long."""
    session, state = receptionist.session, receptionist.state
    if not (session.contact and session.configuration.privacy.remember_callers):
        return None
    try:
        async with asyncio.timeout(1.5):
            if not await identity.recognise(session, state):
                return None
            name = await history.name(session, state)
            language = await history.preferred_language(session, state)
    except (TimeoutError, SQLAlchemyError, ApplicationError):
        logger.warning("caller_name_unavailable", extra={"call_id": str(session.conversation_id)})
        return None
    _take_name(state, name, language)
    return name


def needs_call_back(
    configuration: ClinicConfiguration | None,
    state: ConversationState,
    receptionist: CallReceptionist,
) -> bool:
    """A call the clinic wants returned: it came in while closed, with after-hours set to
    "call back", the caller said something, and nothing was booked or left for the team."""
    if configuration is None or configuration.hours.after_hours != "callback":
        return False
    if configuration.is_open(state.created_at) or state.utterance_count == 0:
        return False
    operation = state.appointment_operation
    booked = operation is not None and operation.status == "completed"
    return not booked and receptionist.tickets == 0 and not receptionist.transferred


def phrase_cache(app: FastAPI, redis: object, tenant_id: UUID) -> PhraseStore:
    """Where the audio of repeated phrases is kept: Redis, or this process for local runs."""
    client = getattr(redis, "client", None)
    if client is not None:
        return PhraseCache(client, str(tenant_id))
    if not isinstance(getattr(app.state, "phrase_cache", None), MemoryPhraseCache):
        app.state.phrase_cache = MemoryPhraseCache()
    return app.state.phrase_cache


def call_preparations(app: FastAPI) -> CallPreparations:
    preparations = getattr(app.state, "call_preparations", None)
    if not isinstance(preparations, CallPreparations):
        preparations = app.state.call_preparations = CallPreparations()
    return preparations


async def prepare_call(
    app: FastAPI, service: CallService, context: CallContext, caller_number: str | None
) -> CallPrep:
    """What the stream needs before its greeting: settings, the directory with the
    caller's name, and the line dialled. The clinic's accounts are looked up too, so
    the stream finds them already read."""
    configuration = await service.settings(context)
    resolver = tenant_resolver(app)

    async def accounts() -> None:
        if resolver is not None:
            await asyncio.gather(
                *(resolver.active(context.tenant_id, kind) for kind in ("stt", "tts", "llm")),
                return_exceptions=True,
            )

    directory, line, knowledge, _ = await asyncio.gather(
        clinic_directory(service.sessions, context.tenant_id, configuration, caller_number),
        _dialled_line(service, context),
        clinic_knowledge(service.sessions, context.tenant_id),
        accounts(),
    )
    return CallPrep(configuration, directory, line, knowledge)


async def read_call(
    service: CallService, context: CallContext, caller_number: str | None
) -> CallPrep:
    """The same, read by the stream itself when nothing was prepared on this server."""
    configuration = await service.settings(context)
    directory, line, knowledge = await asyncio.gather(
        clinic_directory(service.sessions, context.tenant_id, configuration, caller_number),
        _dialled_line(service, context),
        clinic_knowledge(service.sessions, context.tenant_id),
    )
    return CallPrep(configuration, directory, line, knowledge)


def greet_known(receptionist: CallReceptionist, caller: KnownCaller | None) -> str | None:
    """The first name of the one patient this number belongs to, read with the directory,
    so the greeting says it without waiting for a lookup. Recognising them on the call
    (which ties the call to their record) still happens, beside the greeting."""
    session, state = receptionist.session, receptionist.state
    if caller is None or not (session.contact and session.configuration.privacy.remember_callers):
        return None
    _take_name(state, caller.first_name, caller.language)
    return caller.first_name


def _take_name(state: ConversationState, name: str | None, language: str | None) -> None:
    state.caller_name = name or ""
    # A returning caller is answered in their language from the first word, when the
    # clinic still offers it; their words can still change it.
    if (
        language
        and known(language)
        and family(language) in state.language_state.policy.enabled_languages
    ):
        state.language_state.establish(language, 0.9)


async def recognise_quietly(identity: ContactIdentity, receptionist: CallReceptionist) -> None:
    try:
        async with asyncio.timeout(5):
            await identity.recognise(receptionist.session, receptionist.state)
    except (TimeoutError, SQLAlchemyError, ApplicationError):
        logger.warning(
            "caller_recognition_unavailable",
            extra={"call_id": str(receptionist.session.conversation_id)},
        )


def start_timings(pipeline: "VoicePipeline | None", opened_at: float) -> dict[str, int]:
    """Milliseconds from the call's audio beginning to its pipeline starting, recognition
    being ready and the first sound; empty when the pipeline never started."""
    if pipeline is None or pipeline.started_at is None:
        return {}
    setup = round((pipeline.started_at - opened_at) * 1000)
    return {
        "setup_ms": setup,
        **{name: setup + ms for name, ms in pipeline.start_timings().items()},
    }


async def run_media(
    socket: WebSocket,
    service: CallService,
    settings: Settings,
    tenant_id: UUID,
    call_id: UUID,
    credentials: CallProvider | None = None,
) -> None:
    # The account that authenticated this stream: the tenant's own, or the platform's.
    account = credentials or TwilioCredentials.from_settings(settings)
    owned: tuple[LLMProvider, ...] = ()
    # Opens the model's connection while the call is set up.
    warming: asyncio.Task[None] | None = None
    caller_number: str | None = None
    context: CallContext | None = None
    receptionist: CallReceptionist | None = None
    conversation_state: ConversationState | None = None
    conversation_store: ConversationStateStore | None = None
    received = sent = 0
    resuming = False
    configuration: ClinicConfiguration | None = None
    status, reason = "disconnected", "socket_disconnected"
    # Counts what this call sends to speech services; the tasks it starts share it.
    meter = start_metering()
    stream_sid = ""
    opened_at = monotonic()
    pipeline: VoicePipeline | None = None
    try:
        async with asyncio.timeout(10):
            connected = parse_message(await socket.receive_text())
            stream = account.start_stream(
                settings,
                tenant_id,
                call_id,
                connected,
                parse_message(await socket.receive_text()),
                socket.scope["path"],
            )
            candidate, stream_sid, resuming = stream.call, stream.stream_id, stream.resume
            sid = candidate.provider_call_id
            opened_at = monotonic()
            caller_number, prepared = await asyncio.gather(
                (service.resume if resuming else service.start)(candidate, stream_sid),
                call_preparations(socket.app).take(call_id, PREPARATION_WAIT_SECONDS),
            )
            context = candidate
        telemetry = socket.app.state.telemetry
        redis_dep = getattr(getattr(socket.app.state, "resources", None), "redis", None)
        resolver = tenant_resolver(socket.app)
        prepared = prepared or await read_call(service, context, caller_number)
        configuration, directory = prepared.configuration, prepared.directory
        opened_while_open = configuration.is_open(datetime.now(UTC))
        # English in India is recognised and spoken as Indian English, and so on.
        country = clinic_country(configuration.clinic.phone, configuration.clinic.timezone)
        providers = await resolve_call_providers(
            socket.app, settings, tenant_id, configuration.receptionist.languages, country
        )
        models, multilingual = providers.models, providers.multilingual
        # Whose accounts this call's speech is billed to, kept with what it uses.
        meter.recognition_paid_by = "clinic" if providers.stt_connection else "platform"
        meter.voice_paid_by = "clinic" if providers.own_voice else "platform"
        owned, llm = models.owned, models.reply
        warm = getattr(llm, "warm", None)
        if inspect.iscoroutinefunction(warm):
            warming = asyncio.create_task(warm())
        tts = providers.tts
        conv_store = socket.app.state.conversation_store or build_conversation_store(
            settings, redis_dep
        )
        conversation_store = conv_store
        returned = await conv_store.get(tenant_id, call_id) if resuming else None
        initial_conv_state = returned or ConversationStateManager.create_initial_state(
            call_id=call_id,
            tenant_id=tenant_id,
            telephony_call_id=sid,
            caller_phone=caller_number,
            language_policy=configuration.receptionist.languages,
        )
        initial_conv_state.language_state.native_script = tts.name in {
            "sarvam",
            "sarvam_router",
        }
        initial_conv_state.mood_state.enabled = settings.caller_mood_enabled
        if returned is not None:
            # Staff did not pick up: the receptionist carries on with the same call.
            returned.call_state.status = CallStatus.IN_PROGRESS
            returned.call_state.ended_at = None
            returned.safety_state.decision = SafetyDecision.CONTINUE
            returned.active_flow_state.reset()

        def speech_locale() -> str:
            return registry_language(initial_conv_state.language).locale(country)

        stt = providers.speech_to_text(
            socket.app,
            settings,
            speech_locale,
            configuration.receptionist.languages,
            directory.keyterms,
        )
        conversation_state = initial_conv_state
        initial_conv_state.call_state.stream_sid = stream_sid
        await conv_store.save(initial_conv_state, ttl_seconds=CONVERSATION_TTL_SECONDS)
        voice_metrics = VoiceMetrics(telemetry)
        registry, flow, identity = build_tools(service.sessions, settings, resolver)
        history = CallerHistory(service.sessions)
        engine = Engine(
            ModelGateway(
                llm,
                fallback=None if models.backup is llm else models.backup,
                breaker=breaker_for(circuit_registry(socket.app), tenant_id, models.account),
                standby_breaker=breaker_for(
                    circuit_registry(socket.app), tenant_id, models.account + ":standby"
                )
                if models.independent_backup
                else None,
                slot=turn_limits(socket.app).slot(tenant_id),
                # One primary attempt and a bounded fallback, without parallel duplicates.
                retries=0,
                first_words_within=FIRST_WORDS_SECONDS,
            ),
            registry,
            flow,
            # The model's own reading of the risk uses the quicker model and runs beside
            # the reply; the rules always run first.
            SafetyEngine(
                LLMSafetyClassifier(models.quick) if settings.safety_semantic_enabled else None,
                transfer_available=bool(configuration.calls.transfer_targets),
                ask_first=True,
            ),
            identity,
            history,
            ConsentReader(models.quick),
            meter=models.meter,
            lookup=partial(quick_lookup, service.sessions),
        )
        receptionist = CallReceptionist(
            engine=engine,
            session=Session(
                tenant_id,
                call_id,
                "voice",
                context.request_id,
                configuration,
                configuration.receptionist.allowed_tools | VOICE_TOOLS,
                provider_call_id=sid,
                contact=caller_number,
                directory=directory.for_model,
                line=_line_for_model(prepared.line),
                knowledge=prepared.knowledge,
            ),
            state=initial_conv_state,
            store=conv_store,
            store_ttl_seconds=CONVERSATION_TTL_SECONDS,
            service=service,
            sessions=service.sessions,
            settings=settings,
            account=account,
            metrics=voice_metrics,
            summarizer=models.quick,
        )

        async def send_frame(msg: dict[str, Any]) -> None:
            async with asyncio.timeout(5):
                await socket.send_json(account.outbound(msg))

        pipeline = VoicePipeline(
            stream_sid=stream_sid,
            metrics=voice_metrics,
            stt_provider=stt,
            tts_provider=tts,
            send_frame=send_frame,
            on_transcript=receptionist.reply,
            on_resume=receptionist.resume,
            on_silence=receptionist.silence,
            interruption_config=InterruptionConfig(),
            conversation_state=initial_conv_state,
            conversation_store=conv_store,
            conversation_ttl_seconds=CONVERSATION_TTL_SECONDS,
            multilingual_enabled=multilingual,
            phrases=phrase_cache(socket.app, redis_dep, tenant_id),
            # A clinic's chosen voice is an ElevenLabs voice; another service keeps its own.
            voice_id=(
                configuration.receptionist.voice_id or None
                if tts.name in {"elevenlabs", "language_router", "sarvam_router"}
                else None
            ),
        )
        receptionist.pipeline = pipeline
        previous_sequence = stream.sequence
        greeting: asyncio.Task[None] | None = None
        try:
            await pipeline.start()

            async def greet() -> None:
                try:
                    if returned is not None:
                        voice_metrics.record_human_transfer("no_answer")
                        await pipeline.speak(handover_message(returned.language, "no_answer"))
                    else:
                        name = greet_known(receptionist, directory.known)
                        binding = (
                            asyncio.create_task(recognise_quietly(identity, receptionist))
                            if name
                            else None
                        )
                        if binding is None:
                            name = await caller_name(receptionist, identity, history)
                        language = initial_conv_state.language
                        # In a receptionist's order: a caller the clinic trusts by their
                        # number by name, the greeting, that the clinic is closed, and
                        # the greeting's question last.
                        await pipeline.speak_lines(
                            protect_first=True,
                            lines=opening(
                                configuration.receptionist.greeting_in(
                                    language, configuration.clinic.name
                                ),
                                hello=spoken(language, "hello_name", name=name) if name else None,
                                closed=None
                                if opened_while_open
                                else spoken(language, "closed_now"),
                                disclosure=configuration.receptionist.disclosure_in(language),
                            ),
                        )
                        if binding is not None:
                            await binding
                except TTSError as error:
                    # Without a greeting the caller can still speak and be answered.
                    logger.warning(
                        "call_greeting_failed",
                        extra={"call_id": str(call_id), "error_type": error.code},
                    )

            # Greeted while the caller's audio is already being listened to, so they
            # can talk over the greeting the way they would with a person.
            greeting = asyncio.create_task(greet())
            async with asyncio.timeout(configuration.calls.max_duration_minutes * 60):
                while True:
                    async with asyncio.timeout(IDLE_SECONDS):
                        message = parse_message(await socket.receive_text())
                    sequence, event = account.inbound(stream, message)
                    # Validate before ignoring a duplicate. A missing frame is a malformed event.
                    if event == "media" and (
                        message["media"].get("track") != "inbound"
                        or not message["media"].get("payload")
                    ):
                        raise ValueError("Invalid audio event")
                    if account.provider == "telnyx":
                        if event == "media":
                            if sequence <= previous_sequence:
                                continue
                            previous_sequence = sequence
                    elif sequence <= previous_sequence:
                        if event in {"media", "mark", "dtmf"}:
                            continue
                        raise ValueError("Invalid stream sequence")
                    else:
                        previous_sequence = sequence
                    if event == "stop":
                        status = "completed"
                        reason = (
                            "human_transfer"
                            if receptionist.transferred
                            else "receptionist_ended"
                            if receptionist.ended
                            else "stream_stopped"
                        )
                        break
                    if event == "mark":
                        pipeline.acknowledge_playback(message.get("mark", {}).get("name", ""))
                        continue
                    if event == "dtmf":
                        continue
                    if event != "media":
                        raise ValueError("Invalid audio event")
                    audio = decode_audio(message["media"]["payload"])
                    await pipeline.process_inbound_audio(audio)
        finally:
            if greeting is not None and not greeting.done():
                greeting.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await greeting
            received = pipeline.received_frames
            sent = pipeline.sent_frames
            await pipeline.close()
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        reason = "server_shutdown"
        raise
    except TimeoutError:
        status, reason = "disconnected", "stream_timeout"
    except IntegrationUnavailableError as error:
        status, reason = "failed", "integration_unavailable"
        logger.error(
            "call_integration_unavailable",
            extra={"call_id": str(call_id), "error_type": type(error).__name__},
        )
    except (ValueError, KeyError, TypeError, AttributeError, ApplicationError):
        status, reason = "failed", "invalid_stream"
    except Exception as error:
        status, reason = "failed", "pipeline_error"
        # The kind of failure only; never its message, which may carry what was said.
        logger.error(
            "call_pipeline_failed",
            extra={
                "call_id": str(call_id),
                "error_type": type(error).__name__,
                "error_code": getattr(error, "code", None),
            },
        )
    finally:
        if warming is not None and not warming.done():
            warming.cancel()
        for model in owned:
            with suppress(Exception):
                await model.close()
        if conversation_state is not None and conversation_store is not None:
            conversation_state.call_state.status = {
                "completed": CallStatus.COMPLETED,
                "failed": CallStatus.FAILED,
                "disconnected": CallStatus.DISCONNECTED,
            }[status]
            conversation_state.call_state.ended_at = datetime.now(UTC)
            try:
                async with asyncio.timeout(5):
                    await conversation_store.save(conversation_state, CONVERSATION_TTL_SECONDS)
            except Exception:
                logger.error("conversation_cleanup_failed", extra={"call_id": str(call_id)})
        if context is not None:
            post_call_input = None
            if conversation_state is not None:
                try:
                    post_call_input = PostCallInput.capture(conversation_state)
                except ValueError:
                    logger.error("post_call_snapshot_rejected", extra={"call_id": str(call_id)})
            try:
                async with asyncio.timeout(10):
                    await asyncio.shield(
                        service.finish(
                            context,
                            status,
                            reason,
                            received,
                            sent,
                            post_call_input=post_call_input,
                            start_timings=start_timings(pipeline, opened_at),
                            from_stream=True,
                        )
                    )
            except (SQLAlchemyError, TimeoutError, ApplicationError):
                logger.error("call_cleanup_failed", extra={"call_id": str(call_id)})
            with suppress(TimeoutError):
                async with asyncio.timeout(5):
                    await record_call_usage(
                        service.sessions,
                        tenant_id,
                        call_id,
                        meter,
                        stream_sid=stream_sid or None,
                        phone_paid_by="clinic" if account.integration_id else "platform",
                    )
            if (
                status != "failed"
                and receptionist is not None
                and conversation_state is not None
                and needs_call_back(configuration, conversation_state, receptionist)
            ):
                # The clinic asked to call back everyone who rang while it was closed.
                with suppress(SQLAlchemyError, TimeoutError):
                    async with asyncio.timeout(5), service.sessions.begin() as session:
                        await set_tenant_scope(session, tenant_id)
                        await open_ticket(
                            session,
                            tenant_id,
                            source="call",
                            subject="Call back: rang while the clinic was closed",
                            description=(conversation_state.last_caller_utterance or "")[:500],
                            priority="normal",
                            contact=caller_number,
                            call_id=call_id,
                            dedupe_key=f"call:{call_id}:after_hours",
                        )
            if status == "failed":
                # Someone rang and was not helped: the team should know and call back.
                with suppress(SQLAlchemyError, TimeoutError):
                    async with asyncio.timeout(5), service.sessions.begin() as session:
                        await set_tenant_scope(session, tenant_id)
                        await open_ticket(
                            session,
                            tenant_id,
                            source="call",
                            subject="A call could not be answered",
                            description="The receptionist could not take this call. "
                            "Call the person back if their number is shown.",
                            priority="high",
                            contact=caller_number,
                            call_id=call_id,
                            dedupe_key=f"call:{call_id}:failed",
                        )
        with suppress(RuntimeError, WebSocketDisconnect):
            await socket.close(code=1000 if status == "completed" else 1008)


@router.websocket("/webhooks/v1/telnyx/{tenant_id}/{call_id}/resume")
@router.websocket("/webhooks/v1/telnyx/{tenant_id}/{call_id}/media")
@router.websocket("/webhooks/v1/twilio/{tenant_id}/{call_id}/media")
async def media(socket: WebSocket, tenant_id: UUID, call_id: UUID) -> None:
    settings: Settings = socket.app.state.settings
    database = socket.app.state.resources.database
    if not isinstance(database, Database):
        await socket.close(code=1011)
        return
    service = CallService(database.session_factory)
    signature = socket.headers.get("x-twilio-signature", "")
    credentials: CallProvider | None = None
    if socket.url.path.startswith("/webhooks/v1/telnyx/"):
        if (
            not socket.url.query
            and settings.telephony_ready
            and socket.headers.get("telnyx-signature-ed25519")
        ):
            url = (
                settings.telephony_public_base_url.replace("https://", "wss://", 1)
                + socket.url.path
            )
            try:
                for candidate in await telnyx_candidates(socket.app, service, tenant_id, call_id):
                    if candidate.valid_signature(socket.headers, url.encode()):
                        credentials = candidate
                        break
            except (SQLAlchemyError, ApplicationError):
                credentials = None
    elif not socket.url.query and signature and settings.telephony_ready:
        try:
            # The path only selects the call; its stored binding decides which account
            # may sign, so a number reassigned later cannot adopt this stream.
            credentials = matching_credentials(
                settings,
                await call_candidates(socket.app, service, tenant_id, call_id),
                socket.url.path,
                signature,
                websocket=True,
            )
        except (SQLAlchemyError, ApplicationError):
            credentials = None
    if credentials is None:
        await socket.close(code=1008)
        return
    if DRAIN.draining:
        # This server is stopping; the phone service retries elsewhere.
        await socket.close(code=1013)
        return
    await socket.accept()
    with DRAIN.call():
        await run_media(socket, service, settings, tenant_id, call_id, credentials)
