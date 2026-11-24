"""WhatsApp: a message from a patient on WhatsApp goes into their one thread, and the
reply goes back on WhatsApp (Twilio's "whatsapp:" numbers) while WhatsApp allows a free
reply, 24 hours after their message; after that it goes by SMS. Nothing is sent to a
real phone service: the worker talks to a stand-in."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import update

from app.core.database.rls import set_tenant_scope
from app.core.database.session import Database
from app.events.providers import RetryPolicy
from app.events.store import verify_worker_role
from app.integrations.resolver import TenantIntegrationResolver
from app.messaging.models import Conversation
from app.messaging.service import ConversationService, InboundTexts, StaffText
from app.notifications.delivery import MessageDelivery
from app.notifications.models import OutboundMessage
from tests.integration.clinic import PATIENT_NUMBER, Clinic
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy

ACCOUNT = "AC" + "7" * 32


async def test_a_whatsapp_thread_is_answered_on_whatsapp(tenancy: TenancyFixture) -> None:
    clinic = await Clinic(tenancy).open()
    received = await InboundTexts(clinic.sessions).receive(
        clinic.tenant_id,
        clinic.number,
        PATIENT_NUMBER,
        "Is the clinic open on Sunday?",
        "SM" + uuid4().hex,
        "whatsapp",
    )
    [thread] = await clinic.rows(Conversation)
    assert thread.id == received.conversation_id and thread.via == "whatsapp"
    assert thread.whatsapp_until is not None

    conversations = ConversationService(clinic.sessions)
    await conversations.reply(clinic.owner, thread.id, StaffText(body="Yes, from 9 to 1."))
    [first] = [row for row in await clinic.rows(OutboundMessage) if row.kind == "reply"]
    assert first.via == "whatsapp" and first.messaging_service is None

    sent: list[dict[str, list[str]]] = []

    def twilio(request: httpx.Request) -> httpx.Response:
        sent.append(parse_qs(request.content.decode()))
        return httpx.Response(201, json={"sid": "SM" + "1" * 32})

    assert isinstance(tenancy.settings.worker_database_url, SecretStr)
    settings = tenancy.settings.model_copy(
        update={
            "database_url": tenancy.settings.worker_database_url,
            "twilio_account_sid": ACCOUNT,
            "twilio_auth_token": SecretStr("b" * 32),
        }
    )

    async def run_worker() -> None:
        # Other tests share this database; only this clinic's messages go out here.
        async with tenancy.admin.begin() as session:
            await session.execute(
                update(OutboundMessage)
                .where(
                    OutboundMessage.tenant_id != clinic.tenant_id,
                    OutboundMessage.status == "queued",
                )
                .values(status="cancelled")
            )
        worker = Database(settings)
        try:
            delivery = MessageDelivery(
                worker.session_factory,
                settings,
                TenantIntegrationResolver(
                    worker.session_factory, settings, role_check=verify_worker_role, cache_seconds=0
                ),
                transport=httpx.MockTransport(twilio),
                retry=RetryPolicy(max_attempts=1),
            )
            while await delivery.deliver_one():
                pass
        finally:
            await worker.close()

    await run_worker()
    assert sent[0]["To"] == [f"whatsapp:{PATIENT_NUMBER}"]
    assert sent[0]["From"] == [f"whatsapp:{clinic.number}"]

    # A day later WhatsApp no longer takes a free reply: it goes by SMS.
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, clinic.tenant_id)
        await session.execute(
            update(Conversation)
            .where(Conversation.id == thread.id)
            .values(whatsapp_until=datetime.now(UTC) - timedelta(minutes=1))
        )
    await conversations.reply(clinic.owner, thread.id, StaffText(body="Following up on Sunday."))
    await run_worker()
    assert sent[1]["To"] == [PATIENT_NUMBER] and sent[1]["From"] == [clinic.number]
