"""Telnyx v2 messaging events are signed over the timestamp and the raw JSON body."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from app.api.tenancy import DatabaseDependency
from app.calls.service import CallService
from app.core.database.rls import set_tenant_scope
from app.core.security.rate_limit import enforce_rate_limit
from app.core.settings import Settings
from app.notifications.delivery import record_delivery
from app.notifications.inbound import E164, TEXTS_PER_SENDER_PER_MINUTE, receive_text
from app.notifications.models import OutboundMessage
from app.voice.telnyx import TelnyxCredentials
from app.voice.usage import record_usage, text_row

router = APIRouter(prefix="/webhooks/v1/telnyx")


class _Number(BaseModel):
    phone_number: str = Field(pattern=f"^{E164}$")
    status: str | None = None


class _Error(BaseModel):
    code: str


class _WhatsAppText(BaseModel):
    body: str


class _WhatsAppBody(BaseModel):
    text: _WhatsAppText | None = None


class _Cost(BaseModel):
    amount: float | None = Field(default=None, ge=0, lt=100_000_000)
    currency: str | None = Field(default=None, pattern="^[A-Z]{3}$")


class _Payload(BaseModel):
    id: UUID
    direction: str
    type: str
    messaging_profile_id: UUID
    sender: _Number = Field(alias="from")
    to: list[_Number] = Field(min_length=1, max_length=1)
    text: str | None = None
    body: _WhatsAppBody | None = None
    parts: int | None = Field(default=None, ge=1, le=1000)
    cost: _Cost | None = None
    errors: list[_Error] = []
    webhook_url: str | None = None

    @property
    def priced(self) -> tuple[float, str] | None:
        if self.cost and self.cost.amount is not None and self.cost.currency:
            return self.cost.amount, self.cost.currency
        return None


class _Event(BaseModel):
    event_type: str
    payload: _Payload


class _Webhook(BaseModel):
    data: _Event


async def _read(request: Request) -> tuple[bytes, _Event]:
    if not request.app.state.settings.telephony_ready:
        raise HTTPException(503, "Telephony is not configured")
    await enforce_rate_limit(
        request.app.state.resources.redis,
        enabled=request.app.state.rate_limits,
        scope="telnyx_unverified",
        identity=request.client.host if request.client else "unknown",
        limit=1200,
    )
    if request.url.query or request.headers.get("content-type", "").split(";")[0] != (
        "application/json"
    ):
        raise HTTPException(400, "Invalid webhook format")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            raise HTTPException(413, "Webhook is too large")
        body.extend(chunk)
    try:
        return bytes(body), _Webhook.model_validate_json(body).data
    except ValidationError:
        raise HTTPException(400, "Invalid webhook format") from None


async def _verify(
    request: Request, raw: bytes, payload: _Payload, tenant_id: UUID, integration_id: UUID | None
) -> None:
    state = request.app.state
    credentials = await TelnyxCredentials.for_line(
        state.settings, getattr(state, "integration_resolver", None), tenant_id, integration_id
    )
    if credentials is None:
        raise HTTPException(403, "Invalid provider account")
    if not credentials.valid_signature(request.headers, raw) or (
        str(payload.messaging_profile_id) != credentials.messaging_profile_id.lower()
    ):
        raise HTTPException(403, "Invalid provider signature or profile")


@router.post("/sms", status_code=204)
async def incoming_message(request: Request, database: DatabaseDependency) -> Response:
    raw, event = await _read(request)
    payload = event.payload
    if event.event_type != "message.received" or payload.direction != "inbound":
        raise HTTPException(400, "Invalid inbound event")
    sender, to = payload.sender.phone_number, payload.to[0].phone_number
    binding = await CallService(database.session_factory).number_binding(to, "telnyx")
    if binding is None:
        raise HTTPException(403, "Invalid provider account")
    tenant_id, integration_id = binding
    await _verify(request, raw, payload, tenant_id, integration_id)
    await enforce_rate_limit(
        request.app.state.resources.redis,
        enabled=request.app.state.rate_limits,
        scope="telnyx_text",
        identity=f"{tenant_id}:{sender}",
        limit=TEXTS_PER_SENDER_PER_MINUTE,
    )
    via: Literal["sms", "whatsapp"] = "sms"
    text = payload.text
    if payload.type == "WHATSAPP":
        via = "whatsapp"
        text = payload.body.text.body if payload.body and payload.body.text else None
    elif payload.type not in {"SMS", "MMS"}:
        return Response(status_code=204)
    if isinstance(text, str) and text.strip():
        await receive_text(
            request.app,
            database,
            tenant_id,
            to,
            sender,
            text,
            str(payload.id),
            via,
            provider="telnyx",
            integration_id=integration_id,
            segments=1 if via == "whatsapp" else payload.parts,
            priced=payload.priced,
        )
    return Response(status_code=204)


_STATUSES = {
    "queued": "queued",
    "sending": "sending",
    "sent": "sent",
    "delivered": "delivered",
    "read": "read",
    "sending_failed": "failed",
    "delivery_failed": "undelivered",
    "delivery_unconfirmed": "sent",
}


@router.post("/{tenant_id}/messages/{message_id}/status", status_code=204)
async def message_status(
    tenant_id: UUID, message_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    raw, event = await _read(request)
    payload = event.payload
    if event.event_type not in {"message.sent", "message.finalized"} or (
        payload.direction != "outbound"
    ):
        raise HTTPException(400, "Invalid delivery event")
    async with database.session_factory.begin() as session:
        await set_tenant_scope(session, tenant_id)
        row = (
            await session.execute(
                select(OutboundMessage.integration_id, OutboundMessage.provider_message_id).where(
                    OutboundMessage.tenant_id == tenant_id,
                    OutboundMessage.id == message_id,
                    OutboundMessage.telephony_provider == "telnyx",
                    OutboundMessage.channel == "sms",
                    OutboundMessage.sender == payload.sender.phone_number,
                    OutboundMessage.recipient == payload.to[0].phone_number,
                )
            )
        ).first()
    if row is None:
        raise HTTPException(403, "Invalid provider account")
    await _verify(request, raw, payload, tenant_id, row[0])
    # The URL itself isn't signed. Before the worker commits the provider ID, only
    # the callback URL embedded in the signed payload can bind this event to our ID.
    settings: Settings = request.app.state.settings
    if row[1] is not None and row[1] != str(payload.id):
        raise HTTPException(403, "Invalid provider message")
    expected = settings.telephony_public_base_url + request.url.path
    if row[1] is None and payload.webhook_url != expected:
        raise HTTPException(503, "Message binding pending")
    status = _STATUSES.get(payload.to[0].status or "")
    if status:
        code = payload.errors[0].code if payload.errors else ""
        await record_delivery(
            database.session_factory,
            tenant_id,
            message_id,
            str(payload.id),
            status,
            code if code.isdigit() else None,
            provider="telnyx",
        )
    if event.event_type == "message.finalized" and payload.priced:
        usage = text_row(
            tenant_id,
            "out",
            payload.to[0].phone_number,
            payload.parts or 1,
            str(payload.id),
            "clinic" if row[0] else "platform",
            provider="telnyx",
            priced=payload.priced,
        )
        await record_usage(database.session_factory, tenant_id, [usage])
    return Response(status_code=204)
