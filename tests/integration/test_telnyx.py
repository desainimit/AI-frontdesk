"""Isolated DB and HTTP tests. No provider requests leave the process."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import select, update
from starlette.types import Message
from starlette.websockets import WebSocket

from app.ai.models import CallUsage
from app.api.telephony import call_candidates, media, telnyx_candidates
from app.calls.models import PhoneNumber
from app.calls.service import CallService
from app.conversation.store import MemoryConversationStateStore
from app.core.database.session import Database
from app.events.store import verify_worker_role
from app.integrations.resolver import TenantIntegrationResolver
from app.integrations.service import BindNumber, RevisionCommand
from app.integrations.verifiers import ProviderNumber
from app.main import create_app
from app.messaging.models import ConversationMessage
from app.notifications.delivery import MessageDelivery
from app.notifications.models import OutboundMessage
from app.notifications.repository import MessageRepository
from app.notifications.service import view as message_view
from app.platform.reconcile import UsageReconciler
from app.voice.usage import usage_row
from tests.fake_llm import MockLLMProvider
from tests.fake_stt import MockSTTProvider
from tests.fake_tts import MockTTSProvider
from tests.fakes import FakeDependency
from tests.integration.test_integrations import Harness, account_sid, auth_token, phone
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy
from tests.test_telnyx import (
    ACCOUNT,
    API_KEY,
    APP,
    CALL,
    PROFILE,
    PUBLIC,
    signature,
    telnyx_settings,
)

BASE = "/webhooks/v1/telnyx"


async def test_two_connections_signed_lifecycle_and_media(tenancy: TenancyFixture) -> None:
    harness = Harness(tenancy)
    actor = tenancy.context(tenancy.a)
    clinic = actor.tenant_id
    twilio, line, other = account_sid(), phone(), phone()
    harness.verifier.numbers[twilio] = [ProviderNumber("PN" + uuid4().hex, other)]
    original = await harness.twilio(actor, twilio, auth_token())
    await harness.service.bind_number(actor, original.id, BindNumber(number=other))
    service = CallService(harness.sessions)
    twilio_sid = "CA" + uuid4().hex
    from app.calls.service import CallBinding

    assert original.active_version
    first = await service.receive(
        other, twilio_sid, uuid4(), CallBinding(original.id, original.active_version.id)
    )
    await service.start(first, "MZ" + uuid4().hex)
    harness.verifier.numbers[ACCOUNT] = [ProviderNumber("12345678", line)]
    extra = await harness.connect(
        actor,
        "telephony",
        "telnyx",
        {"api_key": API_KEY, "public_key": PUBLIC},
        slot="telnyx",
        account_identifier=ACCOUNT,
        config={"texml_application_id": APP, "messaging_profile_id": PROFILE},
    )
    assert API_KEY not in extra.model_dump_json()
    bound = await harness.service.bind_number(actor, extra.id, BindNumber(number=line))
    async with tenancy.admin.begin() as session:
        main = await session.scalar(
            select(PhoneNumber.number).where(
                PhoneNumber.tenant_id == clinic,
                PhoneNumber.is_main.is_(True),
                PhoneNumber.is_active.is_(True),
            )
        )
        assert main == other
    assert bound.voice_webhook_url.endswith(BASE + "/incoming")
    assert bound.sms_webhook_url.endswith(BASE + "/sms")
    assert await service.number_binding(line, "twilio") is None
    assert await service.number_binding(other, "telnyx") is None
    app = create_app(harness.settings, redis_factory=lambda _: FakeDependency(), rate_limits=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local.test"
        ) as client,
    ):
        assert (await call_candidates(app, service, clinic, first.call_id))[0].account_sid == twilio
        assert not await telnyx_candidates(app, service, clinic, first.call_id)
        await service.finish(first, "completed", "stream_stopped")
        sid = "v3:" + uuid4().hex * 2
        params = {
            "To": line,
            "From": phone(),
            "ConnectionId": APP,
            "AccountSid": ACCOUNT,
            "CallSid": sid,
        }

        async def post(path: str, **changes: str) -> httpx.Response:
            raw = urlencode(params | changes).encode()
            return await client.post(
                BASE + path,
                content=raw,
                headers={
                    **signature(raw),
                    "content-type": "application/x-www-form-urlencoded",
                },
            )

        assert (await client.post(BASE + "/incoming", data=params)).status_code == 403
        assert (await post("/incoming", To=other)).status_code == 403
        assert (await post("/incoming", ConnectionId="999")).status_code == 403
        response = await post("/incoming")
        assert response.status_code == 200 and 'bidirectionalMode="rtp"' in response.text
        assert (await post("/incoming")).text == response.text
        call = next(
            item for item in await service.list(actor, 10, 0) if item.provider_call_id == sid
        )
        assert call.telephony_provider == "telnyx"
        assert not await call_candidates(app, service, clinic, call.id)
        assert not await telnyx_candidates(app, service, tenancy.b.tenant_id, call.id)
        assert (
            await post(
                f"/{clinic}/{call.id}/status", StreamEvent="stream-error", CallSid=twilio_sid
            )
        ).status_code == 403
        app.state.stt_provider = MockSTTProvider()
        app.state.tts_provider = MockTTSProvider()
        app.state.llm_provider = MockLLMProvider()
        app.state.conversation_store = MemoryConversationStateStore()
        path = f"{BASE}/{clinic}/{call.id}/media"
        stream_url = harness.settings.telephony_public_base_url.replace("https", "wss") + path
        headers = [(k.encode(), v.encode()) for k, v in signature(stream_url.encode()).items()]
        inbound: asyncio.Queue[Message] = asyncio.Queue()
        outbound: asyncio.Queue[Message] = asyncio.Queue()
        scope: dict[str, Any] = {
            "type": "websocket",
            "scheme": "wss",
            "path": path,
            "app": app,
            "headers": headers,
            "query_string": b"",
        }
        await inbound.put({"type": "websocket.connect"})
        socket = WebSocket(scope, inbound.get, outbound.put)
        stream_id = str(uuid4())

        async def send(frame: dict[str, Any]) -> None:
            await inbound.put({"type": "websocket.receive", "text": json.dumps(frame)})

        await send({"event": "connected", "version": "1.0.0"})
        await send(
            {
                "event": "start",
                "sequence_number": "1",
                "stream_id": stream_id,
                "start": {
                    "user_id": ACCOUNT,
                    "call_control_id": sid,
                    "media_format": {"encoding": "PCMU", "sample_rate": 8000, "channels": 1},
                },
            }
        )
        for _ in range(2):
            await send(
                {
                    "event": "media",
                    "sequence_number": "2",
                    "stream_id": stream_id,
                    "media": {
                        "track": "inbound",
                        "chunk": "1",
                        "payload": base64.b64encode(bytes(160)).decode(),
                    },
                }
            )
        async with asyncio.timeout(20):
            running = asyncio.create_task(media(socket, clinic, call.id))
            assert (await outbound.get())["type"] == "websocket.accept"
            frame = await outbound.get()
            assert frame["type"] == "websocket.send" and "streamSid" not in frame["text"]
            assert json.loads(frame["text"])["event"] == "media"
            delayed = await post(
                f"/{clinic}/{call.id}/status", StreamEvent="stream-stopped", StreamSid=str(uuid4())
            )
            assert delayed.status_code == 204
            assert (
                next(item for item in await service.list(actor, 10, 0) if item.id == call.id).status
                == "active"
            )
            await send(
                {
                    "event": "stop",
                    "stream_id": stream_id,
                    "sequence_number": "3",
                    "stop": {"call_control_id": sid},
                }
            )
            await running
        for _ in range(2):
            assert (
                await post("/status", CallStatus="completed", CallDuration="12")
            ).status_code == 204
        done = next(item for item in await service.list(actor, 10, 0) if item.id == call.id)
        assert done.status == "completed" and done.received_frames == 1
        await harness.service.disconnect(
            actor, original.id, RevisionCommand(revision=original.revision)
        )
        async with tenancy.admin.begin() as session:
            assert (
                await session.scalar(
                    select(PhoneNumber.number).where(
                        PhoneNumber.tenant_id == clinic,
                        PhoneNumber.is_main.is_(True),
                        PhoneNumber.is_active.is_(True),
                    )
                )
                == line
            )


async def test_shared_line_keeps_platform_account_after_connecting_business(
    tenancy: TenancyFixture,
) -> None:
    from tests.test_telephony import sign

    sid, token, line = account_sid(), auth_token(), phone()
    harness = Harness(tenancy, twilio_account_sid=sid, twilio_auth_token=SecretStr(token))
    actor = tenancy.context(tenancy.a)
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=actor.tenant_id, number=line, is_main=True))
        await session.flush()
        mid = await MessageRepository(session, actor).enqueue(
            channel="sms",
            kind="reply",
            sender=line,
            recipient=phone(),
            body="Test",
            dedupe_key=str(uuid4()),
            available_at=datetime.now(UTC) - timedelta(hours=4),
        )
    assert mid
    own_sid, own_token = account_sid(), auth_token()
    await harness.twilio(actor, own_sid, own_token)
    checks = {c.key: c.status for c in (await harness.readiness.readiness(actor)).checks}
    assert checks["phone_number"] == checks["telephony_connection"] == "ready"
    message_sid = "SM" + uuid4().hex

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(f"/Accounts/{sid}/Messages.json")
        return httpx.Response(201, json={"sid": message_sid})

    settings = harness.settings
    worker = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
    try:
        delivery = MessageDelivery(
            worker.session_factory,
            settings,
            harness.resolver,
            transport=httpx.MockTransport(answer),
        )
        assert await delivery.deliver_one()
    finally:
        await worker.close()
    app = create_app(settings, redis_factory=lambda _: FakeDependency(), rate_limits=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        for path, params in (
            (
                "/webhooks/v1/twilio/incoming",
                {"AccountSid": sid, "To": line, "CallSid": "CA" + uuid4().hex},
            ),
            (
                f"/webhooks/v1/twilio/{actor.tenant_id}/messages/{mid}/status",
                {"AccountSid": sid, "MessageSid": message_sid, "MessageStatus": "delivered"},
            ),
        ):
            own = settings.model_copy(update={"twilio_auth_token": SecretStr(own_token)})
            wrong = {**params, "AccountSid": own_sid}
            rejected = await client.post(
                path, data=wrong, headers={"x-twilio-signature": sign(own, path, wrong)}
            )
            assert rejected.status_code == 403
            headers = {"x-twilio-signature": sign(settings, path, params)}
            response = await client.post(path, data=params, headers=headers)
            assert response.is_success
    async with tenancy.admin.begin() as session:
        sent = await session.get(OutboundMessage, mid)
        assert sent and sent.status == "sent" and sent.delivery_status == "delivered"
        assert message_view(sent).telephony_provider == "twilio"


async def test_telnyx_billing_and_message_failures(tenancy: TenancyFixture) -> None:
    settings = telnyx_settings(tenancy.settings)
    actor = tenancy.context(tenancy.a)
    tenant, line = actor.tenant_id, phone()
    now = datetime.now(UTC)
    due = datetime(2001, 1, 1, tzinfo=UTC)
    ids: dict[UUID, int] = {}
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=tenant, number=line, telephony_provider="telnyx"))
        session.add(
            usage_row(
                tenant,
                None,
                "phone",
                "telnyx:line",
                1.0,
                paid_by="platform",
                source="estimate",
                ref=CALL,
                check_after=due,
            )
        )
        await session.flush()
        for status in (429, 503, 422):
            mid = await MessageRepository(session, actor).enqueue(
                channel="sms",
                kind="reply",
                recipient=phone(),
                sender=line,
                body="Test",
                dedupe_key=str(uuid4()),
                available_at=now - timedelta(hours=5),
            )
            assert mid
            ids[mid] = status

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + API_KEY
        if request.method == "GET":
            assert request.url.path == f"/v2/texml/Accounts/{ACCOUNT}/Calls/{CALL}"
            return httpx.Response(
                200,
                json={
                    "sid": CALL,
                    "status": "completed",
                    "price": "0.10",
                    "price_unit": "USD",
                    "duration": "95",
                },
            )
        return httpx.Response(
            ids[UUID(request.headers["idempotency-key"])], json={"errors": [{"detail": "private"}]}
        )

    worker = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
    try:
        resolver = TenantIntegrationResolver(
            worker.session_factory, settings, role_check=verify_worker_role
        )
        transport = httpx.MockTransport(answer)
        assert await UsageReconciler(
            worker.session_factory, settings, resolver, transport=transport, clock=lambda: due
        ).check_one()
        sender = MessageDelivery(worker.session_factory, settings, resolver, transport=transport)
        for _ in ids:
            assert await sender.deliver_one()
    finally:
        await worker.close()
    async with tenancy.admin.begin() as session:
        price = await session.scalar(
            select(CallUsage).where(CallUsage.tenant_id == tenant, CallUsage.ref == CALL)
        )
        assert (
            price
            and price.source == "provider"
            and price.units == 2
            and float(price.cost or 0) == 0.1
        )
        for mid, status in ids.items():
            row = await session.get(OutboundMessage, mid)
            assert row and row.status == ("failed" if status == 422 else "queued")
            assert (
                row.last_error
                == {
                    429: "provider_rate_limited",
                    503: "provider_unavailable",
                    422: "provider_rejected",
                }[status]
            )
            if row.status == "queued":
                row.status = "cancelled"


async def test_messages_stay_on_original_line(tenancy: TenancyFixture) -> None:
    settings = telnyx_settings(tenancy.settings)
    actor = tenancy.context(tenancy.a)
    tenant = actor.tenant_id
    line, recipient = phone(), phone()
    async with tenancy.admin.begin() as session:
        session.add(
            PhoneNumber(tenant_id=tenant, number=line, telephony_provider="telnyx", is_main=True)
        )
        await session.flush()
        repo = MessageRepository(session, actor)
        ids = [
            await repo.enqueue(
                channel="sms",
                kind="reply",
                via=via,
                recipient=recipient,
                sender=line,
                body="Test reply",
                available_at=datetime.now(UTC) - timedelta(hours=4),
                dedupe_key=str(uuid4()),
            )
            for via in ("sms", "whatsapp")
        ]
        await session.execute(
            update(PhoneNumber).where(PhoneNumber.tenant_id == tenant).values(is_main=False)
        )
        session.add(PhoneNumber(tenant_id=tenant, number=phone(), is_main=True))
    sent: dict[UUID, tuple[str, str]] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + API_KEY
        assert request.url.host == "api.telnyx.com"
        payload = json.loads(request.content)
        assert payload["from"] == line and payload["messaging_profile_id"] == PROFILE
        mid = UUID(request.headers["idempotency-key"])
        sid = str(uuid4())
        sent[mid] = (sid, request.url.path)
        return httpx.Response(200, json={"data": {"id": sid}})

    worker = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
    try:
        delivery = MessageDelivery(
            worker.session_factory,
            settings,
            TenantIntegrationResolver(
                worker.session_factory, settings, role_check=verify_worker_role
            ),
            transport=httpx.MockTransport(answer),
        )
        assert await delivery.deliver_one() and await delivery.deliver_one()
    finally:
        await worker.close()
    assert {path for _, path in sent.values()} == {"/v2/messages", "/v2/messages/whatsapp"}
    mid = ids[0]
    assert mid
    app = create_app(settings, redis_factory=lambda _: FakeDependency(), rate_limits=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local.test"
        ) as client,
    ):

        async def report(path: str, event: str, payload: dict[str, Any]) -> int:
            raw = json.dumps({"data": {"event_type": event, "payload": payload}}).encode()
            response = await client.post(
                BASE + path,
                content=raw,
                headers={**signature(raw), "content-type": "application/json"},
            )
            return response.status_code

        payload: dict[str, Any] = {
            "id": sent[mid][0],
            "type": "SMS",
            "direction": "outbound",
            "messaging_profile_id": PROFILE,
            "from": {"phone_number": line},
            "to": [{"phone_number": recipient, "status": "delivered"}],
        }
        status = f"/{tenant}/messages/{mid}/status"
        assert await report(status, "message.finalized", payload | {"id": str(uuid4())}) == 403
        payload["cost"] = {"amount": "0.002", "currency": "USD"}
        assert await report(status, "message.finalized", payload) == 204
        payload["to"][0]["status"] = "sent"
        assert await report(status, "message.sent", payload) == 204
        inbound = {
            "id": str(uuid4()),
            "type": "SMS",
            "direction": "inbound",
            "text": "STOP",
            "messaging_profile_id": PROFILE,
            "from": {"phone_number": recipient},
            "to": [{"phone_number": line}],
        }
        assert (
            await report(
                "/sms", "message.received", inbound | {"messaging_profile_id": str(uuid4())}
            )
            == 403
        )
        for _ in range(2):
            assert await report("/sms", "message.received", inbound) == 204
        async with tenancy.admin.begin() as session:
            price = await session.scalar(
                select(CallUsage).where(
                    CallUsage.tenant_id == tenant, CallUsage.ref == sent[mid][0]
                )
            )
            assert price and price.source == "provider" and float(price.cost or 0) == 0.002
            row = await session.get(OutboundMessage, mid)
            assert row and row.delivery_status == "delivered" and row.telephony_provider == "telnyx"
            log = message_view(row)
            assert (log.telephony_provider, log.via, log.delivery_status) == (
                "telnyx",
                "sms",
                "delivered",
            )
            assert (
                len(
                    (
                        await session.scalars(
                            select(ConversationMessage).where(
                                ConversationMessage.provider_message_id == inbound["id"]
                            )
                        )
                    ).all()
                )
                == 1
            )
