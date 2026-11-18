"""Token usage: the administrator sees what each clinic used, and only they can."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select, update

from app.ai.models import AiTurn, CallUsage
from app.calls.models import PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.core.database.session import Database
from app.core.errors import NotFoundError
from app.events.store import verify_worker_role
from app.integrations.resolver import TenantIntegrationResolver
from app.platform.models import PlatformSettings
from app.platform.policies import PlatformContext, PlatformRole
from app.platform.reconcile import NumberRental, UsageReconciler
from app.platform.usage import PlatformUsageService
from app.voice.usage import save_usage, text_row, usage_row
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

    def used(
        kind: str,
        service: str,
        units: float,
        cost: float | None,
        currency: str,
        paid_by: str = "platform",
        source: str = "measured",
    ) -> CallUsage:
        return CallUsage(
            tenant_id=tenant,
            call_id=call,
            kind=kind,
            service=service,
            units=units,
            cost=cost,
            currency=currency,
            paid_by=paid_by,
            source=source,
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
                    used("phone", "twilio:local", 2, 0.017, "USD", source="estimate"),
                    used("phone", "twilio:stream", 2, 0.0088, "USD"),
                    used("phone", "twilio:transfer", 1, 0.014, "USD", source="provider"),
                    used("phone", "twilio:other", 1, None, "USD"),
                    used("text", "twilio:sms:out", 2, 0.025, "USD", source="estimate"),
                    used("number", "twilio:number:US:local", 1, 0.0371, "USD", source="provider"),
                    # On the clinic's own accounts: counted, priced, not the platform's cost.
                    used("voice", "elevenlabs:flash", 1000, 0.04, "USD", paid_by="clinic"),
                    used("phone", "twilio:local", 3, 0.0255, "USD", paid_by="clinic"),
                ]
            )
        today = now.date()
        clinics = {row.tenant_id: row for row in await usage.clinics(administrator, today, today)}
        costs = clinics[tenant].costs
        # ₹0.98 at ₹50 to the dollar.
        assert costs.recognition_usd == pytest.approx(0.0196)
        assert costs.recognition_minutes == pytest.approx(2.0)
        assert costs.voice_usd == pytest.approx(0.02) and costs.voice_characters == 1500
        assert costs.phone_usd == pytest.approx(0.0398)
        assert costs.call_minutes == 6 and costs.transfer_minutes == 1
        assert costs.text_segments == 2 and costs.texts_usd == pytest.approx(0.025)
        assert costs.numbers_usd == pytest.approx(0.0371) and costs.number_days == 1
        assert costs.unpriced == ["twilio:other"]
        assert costs.clinic_paid == {"voice": 0.04, "phone": 0.0255}
        assert costs.clinic_paid_usd == pytest.approx(0.0655)
        # The line and the text still wait for Twilio's own price.
        assert costs.estimated_usd == pytest.approx(0.042)
        assert costs.total_usd == pytest.approx(
            costs.ai_usd + 0.0196 + 0.02 + 0.0398 + 0.025 + 0.0371, abs=1e-4
        )
        days = await usage.clinic(administrator, tenant, today, today)
        assert [day.costs.total_usd for day in days] == [costs.total_usd]
    finally:
        async with tenancy.admin.begin() as session:
            await session.execute(update(PlatformSettings).values(rupees_per_dollar=rate))
            await set_tenant_scope(session, tenant)
            await session.execute(delete(CallUsage).where(CallUsage.tenant_id == tenant))


ACCOUNT = "AC" + "7" * 32
CALL = "CA" + "5" * 32
LEG = "CA" + "6" * 32
TEXT = "SM" + "8" * 32


async def test_the_worker_replaces_estimates_with_twilios_own_price(
    tenancy: TenancyFixture,
) -> None:
    tenant = tenancy.a.tenant_id
    now = datetime.now(UTC)
    due = now - timedelta(minutes=1)
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        line = usage_row(
            tenant,
            None,
            "phone",
            "twilio:other",
            1.0,
            paid_by="platform",
            source="estimate",
            ref=CALL,
            check_after=due,
        )
        # The same call reported again, longer (it came back from a transfer): one row.
        longer = usage_row(
            tenant,
            None,
            "phone",
            "twilio:other",
            2.0,
            paid_by="platform",
            source="estimate",
            ref=CALL,
            check_after=due,
        )
        text = text_row(tenant, "out", "+14155550100", 1, TEXT, "platform")
        text.check_after = due
        await save_usage(session, [line, longer, text])
        number = PhoneNumber(tenant_id=tenant, number="+1" + str(uuid4().int)[:10])
        session.add(number)

    base = f"/2010-04-01/Accounts/{ACCOUNT}"
    answers = {
        f"{base}/Calls/{CALL}.json": {
            "status": "completed",
            "duration": "100",
            "price": "-0.0900",
            "price_unit": "USD",
        },
        f"{base}/Calls.json": {
            "calls": [
                {
                    "sid": LEG,
                    "status": "completed",
                    "duration": "40",
                    "price": "-0.0140",
                    "price_unit": "USD",
                }
            ]
        },
        f"{base}/Messages/{TEXT}.json": {
            "status": "delivered",
            "num_segments": "1",
            "price": "-0.0079",
            "price_unit": "USD",
        },
        "/v1/PhoneNumbers/Countries/US": {
            "price_unit": "USD",
            "phone_number_prices": [{"number_type": "local", "current_price": "1.15"}],
        },
    }

    def twilio(request: httpx.Request) -> httpx.Response:
        found = answers.get(request.url.path)
        return httpx.Response(404, json={}) if found is None else httpx.Response(200, json=found)

    assert isinstance(tenancy.settings.worker_database_url, SecretStr)
    settings = tenancy.settings.model_copy(
        update={
            "database_url": tenancy.settings.worker_database_url,
            "twilio_account_sid": ACCOUNT,
            "twilio_auth_token": SecretStr("a" * 32),
        }
    )
    worker = Database(settings)
    try:
        resolver = TenantIntegrationResolver(
            worker.session_factory, settings, role_check=verify_worker_role, cache_seconds=0
        )
        transport = httpx.MockTransport(twilio)
        prices = UsageReconciler(worker.session_factory, settings, resolver, transport=transport)
        # Other tests share this database: only this clinic's rows are looked at below.
        for _ in range(50):
            if not await prices.check_one():
                break
        rental = NumberRental(worker.session_factory, settings, resolver, transport=transport)
        while await rental.charge_one():
            pass
        assert not await rental.charge_one()
    finally:
        await worker.close()

    try:
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenant)
            rows = {
                (row.kind, row.ref): row
                for row in await session.scalars(
                    select(CallUsage).where(CallUsage.tenant_id == tenant)
                )
            }
        call = rows[("phone", CALL)]
        assert (call.source, float(call.units), float(call.cost or 0)) == ("provider", 2, 0.09)
        assert call.check_after is None and call.currency == "USD"
        leg = rows[("phone", LEG)]
        assert (leg.service, float(leg.cost or 0), leg.source) == (
            "twilio:transfer",
            0.014,
            "provider",
        )
        sent = rows[("text", TEXT)]
        assert (sent.source, float(sent.cost or 0)) == ("provider", 0.0079)
        day = now.date()
        rent = rows[("number", f"{number.id}:{day.isoformat()}")]
        days = (date(day.year + day.month // 12, day.month % 12 + 1, 1) - timedelta(days=1)).day
        assert float(rent.cost or 0) == pytest.approx(1.15 / days, abs=1e-9)
        assert rent.source == "provider" and rent.paid_by == "platform"
    finally:
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenant)
            await session.execute(delete(CallUsage).where(CallUsage.tenant_id == tenant))
            await session.execute(
                update(PhoneNumber).where(PhoneNumber.id == number.id).values(is_active=False)
            )
