"""Token usage: the administrator sees what each clinic used, and only they can."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from app.ai.models import AiTurn, CallUsage
from app.core.database.rls import set_tenant_scope
from app.core.errors import NotFoundError
from app.notifications.models import OutboundMessage
from app.platform.models import PlatformSettings
from app.platform.policies import PlatformContext, PlatformRole
from app.platform.usage import PlatformUsageService
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy
from tests.integration.workspaces import create_platform_admin


def turn(tenant_id: UUID, channel: str, tokens: int, at: datetime) -> AiTurn:
    return AiTurn(
        tenant_id=tenant_id,
        channel=channel,
        model="test-model",
        input_tokens=tokens,
        output_tokens=tokens // 10,
        cached_tokens=tokens // 2,
        outcome="answered",
        cost_usd=0.01,
        checks_cost_usd=0.002,
        created_at=at,
    )


async def test_tokens_are_totalled_per_clinic_and_per_day(tenancy: TenancyFixture) -> None:
    signed_in = await create_platform_admin(tenancy.admin)
    administrator = PlatformContext(
        signed_in.account_id, signed_in.session_id, uuid4(), PlatformRole.SUPER_ADMIN
    )
    usage = PlatformUsageService(tenancy.database.session_factory)
    today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    try:
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenancy.a.tenant_id)
            session.add_all(
                [
                    turn(tenancy.a.tenant_id, "voice", 1000, today),
                    turn(tenancy.a.tenant_id, "test", 200, today),
                    turn(tenancy.a.tenant_id, "sms", 500, yesterday),
                    # Outside the range: not counted.
                    turn(tenancy.a.tenant_id, "voice", 9000, today - timedelta(days=30)),
                ]
            )
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenancy.b.tenant_id)
            session.add(turn(tenancy.b.tenant_id, "voice", 100, today))

        start, end = yesterday.date(), today.date()
        clinics = {row.tenant_id: row for row in await usage.clinics(administrator, start, end)}
        a, b = clinics[tenancy.a.tenant_id], clinics[tenancy.b.tenant_id]
        assert (a.replies, a.input_tokens, a.output_tokens) == (3, 1700, 170)
        assert a.cached_tokens == 850 and a.test_tokens == 220
        assert a.cost_usd == pytest.approx(0.036)
        assert a.name == "Tenant A" and a.last_used_at == today
        assert (b.replies, b.input_tokens) == (1, 100)

        days = await usage.clinic(administrator, tenancy.a.tenant_id, start, end)
        assert [(day.day, day.input_tokens) for day in days] == [(start, 500), (end, 1200)]
        assert days[1].test_tokens == 220

        with pytest.raises(NotFoundError):
            await usage.clinic(administrator, uuid4(), start, end)
        old = (date(2000, 1, 1), date(2000, 1, 2))
        assert await usage.clinic(administrator, tenancy.b.tenant_id, *old) == []
    finally:
        for tenant in (tenancy.a, tenancy.b):
            async with tenancy.admin.begin() as session:
                await set_tenant_scope(session, tenant.tenant_id)
                await session.execute(delete(AiTurn).where(AiTurn.tenant_id == tenant.tenant_id))


async def test_calls_and_texts_add_their_costs_in_dollars(tenancy: TenancyFixture) -> None:
    signed_in = await create_platform_admin(tenancy.admin)
    administrator = PlatformContext(
        signed_in.account_id, signed_in.session_id, uuid4(), PlatformRole.SUPER_ADMIN
    )
    usage = PlatformUsageService(tenancy.database.session_factory)
    tenant = tenancy.b.tenant_id
    now = datetime.now(UTC)
    call = uuid4()

    def used(kind: str, service: str, units: float, cost: float | None, currency: str) -> CallUsage:
        return CallUsage(
            tenant_id=tenant,
            call_id=call,
            kind=kind,
            service=service,
            units=units,
            cost=cost,
            currency=currency,
        )

    async with tenancy.admin.begin() as session:
        rate = await session.scalar(select(PlatformSettings.rupees_per_dollar))
        await session.execute(update(PlatformSettings).values(rupees_per_dollar=50))
    try:
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenant)
            session.add_all(
                [
                    used("recognition", "sarvam", 120, 0.98, "INR"),
                    used("voice", "elevenlabs:flash", 500, 0.02, "USD"),
                    used("phone", "twilio:local", 2, 0.017, "USD"),
                    used("phone", "twilio:stream", 2, 0.0088, "USD"),
                    used("phone", "twilio:other", 1, None, "USD"),
                    OutboundMessage(
                        tenant_id=tenant,
                        channel="sms",
                        kind="reply",
                        recipient="+14155550100",
                        sender="+14155550199",
                        body="a" * 200,
                        dedupe_key=f"usage-{uuid4().hex}",
                        status="sent",
                        sent_at=now,
                    ),
                ]
            )
        today = now.date()
        clinics = {row.tenant_id: row for row in await usage.clinics(administrator, today, today)}
        costs = clinics[tenant].costs
        # ₹0.98 at ₹50 to the dollar.
        assert costs.recognition_usd == pytest.approx(0.0196)
        assert costs.recognition_minutes == pytest.approx(2.0)
        assert costs.voice_usd == pytest.approx(0.02) and costs.voice_characters == 500
        assert costs.phone_usd == pytest.approx(0.0258) and costs.call_minutes == 3
        assert costs.text_segments == 2 and costs.texts_usd == pytest.approx(0.025)
        assert costs.unpriced == ["twilio:other"]
        assert costs.total_usd == pytest.approx(
            costs.ai_usd + 0.0196 + 0.02 + 0.0258 + 0.025, abs=1e-4
        )
        days = await usage.clinic(administrator, tenant, today, today)
        assert [day.costs.total_usd for day in days] == [costs.total_usd]
    finally:
        async with tenancy.admin.begin() as session:
            await session.execute(update(PlatformSettings).values(rupees_per_dollar=rate))
            await set_tenant_scope(session, tenant)
            await session.execute(delete(CallUsage).where(CallUsage.tenant_id == tenant))
            await session.execute(
                delete(OutboundMessage).where(OutboundMessage.tenant_id == tenant)
            )
