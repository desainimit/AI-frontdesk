import asyncio
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update

from app.api.packages import signed
from app.appointments.commands import BookAppointment, RecordVisit
from app.appointments.errors import AppointmentStateError
from app.appointments.models import Appointment, SessionPurchase
from app.appointments.service import AppointmentService
from app.clinic.schemas import ServiceCommand
from app.clinic.service import ClinicService
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.integrations.resolver import ResolvedIntegration
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from tests.integration.clinic import Clinic
from tests.integration.test_appointment_series import at
from tests.integration.test_support_access import application
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


def test_signed_events_are_bound_to_raw_body_and_timestamp() -> None:
    now = int(time.time())
    for stamp in [now, now - 400]:
        mac = hmac.digest(b"test", f"{stamp}.data".encode(), hashlib.sha256).hex()
        header = f"t={stamp},v1={mac}"
        assert signed(b"data", header, "test") is (stamp == now)
        assert not signed(b"changes", header, "test")
        assert not signed(b"data", header, "another")


async def test_checkout_then_single_redemption_and_undo(
    tenancy: TenancyFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = await ClinicService(uow).save_service(
        clinic.owner, ServiceCommand(name="Class", duration_minutes=30)
    )
    appointments = AppointmentService(uow)
    bookings = [
        await appointments.book(
            clinic.owner,
            BookAppointment(
                patient_id=clinic.patient_id,
                provider_id=clinic.provider_id,
                service_id=service.id,
                starts_at=at(2, hour),
            ),
        )
        for hour in (10, 11)
    ]
    now = datetime.now(UTC)
    async with tenancy.admin.begin() as db:
        await set_tenant_scope(db, clinic.tenant_id)
        for i, row in enumerate(bookings):
            await db.execute(
                update(Appointment)
                .where(Appointment.id == row.id)
                .values(
                    starts_at=now - timedelta(hours=i + 2), ends_at=now - timedelta(hours=i + 1)
                )
            )
    await SettingsService(clinic.sessions).save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {
            "packs": [
                {
                    "name": "One class",
                    "price_id": "price_123",
                    "credits": 1,
                    "valid_days": 30,
                    "service_id": str(service.id),
                }
            ]
        },
    )
    order_id = uuid4()

    async def fake_connection(_request: Any, _database: Any, tenant: UUID) -> ResolvedIntegration:
        return ResolvedIntegration(
            tenant,
            uuid4(),
            uuid4(),
            "stripe",
            "payments",
            "primary",
            None,
            {},
            {"webhook_secret": SecretStr("test")},
        )

    async def fake_stripe(_account: Any, order: SessionPurchase, _origin: str) -> dict[str, Any]:
        assert order.id == order_id and order.price_id == "price_123"
        data: dict[str, Any] = {
            "id": "cs_test_example",
            "mode": "payment",
            "client_reference_id": str(order_id),
        }
        if not order.checkout_id:
            return data | {"status": "open", "url": "https://checkout.stripe.com/c/pay/example"}
        return data | {
            "status": "complete",
            "payment_status": "paid",
            "amount_total": 1000,
            "payment_intent": {
                "latest_charge": {
                    "id": "ch_Example",
                    "paid": True,
                    "captured": True,
                    "amount_refunded": 0,
                    "disputed": False,
                    "amount": 1000,
                    "created": int(now.timestamp()),
                }
            },
        }

    monkeypatch.setattr("app.api.packages.connection", fake_connection)
    monkeypatch.setattr("app.api.packages.stripe", fake_stripe)
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test/api/v1/",
            headers=tenancy.a.headers,
        ) as client,
    ):
        url = f"patients/{clinic.patient_id}/packages"
        result = await client.post(url, json={"price_id": "price_123", "order_id": str(order_id)})
        assert result.status_code == 200, result.text
        assert result.json()["purchase"]["remaining"] == 0
        event = json.dumps(
            {
                "type": "checkout.session.completed",
                "data": {"object": {"client_reference_id": str(order_id), "id": "cs_test_example"}},
            }
        ).encode()
        stamp = str(int(time.time()))
        mac = hmac.digest(b"test", stamp.encode() + b"." + event, hashlib.sha256).hex()
        headers = {"stripe-signature": f"t={stamp},v1={mac}"}
        webhook = f"http://test/webhooks/v1/stripe/{clinic.tenant_id}"
        assert (
            await client.post(webhook, headers=headers, content=event + b" ")
        ).status_code == 400
        assert (await client.post(webhook, headers=headers, content=event)).status_code == 204
        assert (await client.get(url)).json()["purchases"][0]["remaining"] == 1
        refresh = f"{url}/{order_id}/refresh"
        assert (await client.post(refresh, headers=tenancy.b.headers)).status_code == 404
        assert (await client.post(refresh)).json()["purchase"]["remaining"] == 1

        async def redeem(identity: UUID) -> int:
            response = await client.post(
                f"appointments/{identity}/visit",
                json={"expected_version": 1, "outcome": "completed", "purchase_id": str(order_id)},
            )
            return response.status_code

        assert sorted(await asyncio.gather(*(redeem(b.id) for b in bookings))) == [200, 409]
        assert (await client.post(webhook, headers=headers, content=event)).status_code == 204
        assert (await client.post(refresh)).json()["purchase"]["remaining"] == 0
        chosen = next(row for row in await clinic.rows(Appointment) if row.purchase_id is not None)
        await appointments.record_visit(
            clinic.owner, chosen.id, RecordVisit(outcome="booked", expected_version=2)
        )
        assert (await client.post(refresh)).json()["purchase"]["remaining"] == 1
        paused = await client.post(f"{url}/{order_id}/pause")
        assert paused.json()["purchase"]["status"] == "paused"
        with pytest.raises(AppointmentStateError):
            await appointments.record_visit(
                clinic.owner,
                chosen.id,
                RecordVisit(outcome="completed", expected_version=3, purchase_id=order_id),
            )
        for _ in range(2):
            restored = await client.post(f"{url}/{order_id}/resume")
            snapshot = restored.json()["purchase"]
            assert snapshot["status"] == "paid" and snapshot["remaining"] == 1
            assert snapshot["expires_at"] == paused.json()["purchase"]["expires_at"]


@pytest.mark.parametrize("partial_amount", [None, 450])
async def test_billing_cycles_and_refund_safety(
    partial_amount: int | None,
    tenancy: TenancyFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clinic = await Clinic(tenancy).open()
    uow = UnitOfWork(clinic.sessions)
    service = await ClinicService(uow).save_service(
        clinic.owner, ServiceCommand(name="Class", duration_minutes=30)
    )
    visit = await AppointmentService(uow).book(
        clinic.owner,
        BookAppointment(
            patient_id=clinic.patient_id,
            provider_id=clinic.provider_id,
            starts_at=at(4, 10),
            service_id=service.id,
        ),
    )
    await SettingsService(clinic.sessions).save(
        clinic.owner,
        SettingsSection.SCHEDULING,
        {
            "packs": [
                {
                    "name": "Reserve",
                    "price_id": "price_Dep",
                    "service_id": str(service.id),
                    "kind": "deposit",
                    "allow_refunds": True,
                    "valid_days": 1,
                    "credits": 1,
                },
                {
                    "name": "Gold",
                    "price_id": "price_Gold",
                    "service_id": str(service.id),
                    "kind": "membership",
                    "allow_promotions": True,
                    "rollover_limit": 1,
                    "valid_days": 30,
                    "credits": 3,
                },
            ]
        },
    )

    async def account(_request: Any, _database: Any, tenant: UUID) -> ResolvedIntegration:
        return ResolvedIntegration(
            tenant,
            uuid4(),
            uuid4(),
            "stripe",
            "payments",
            "primary",
            None,
            {},
            {"webhook_secret": SecretStr("test"), "api_key": SecretStr("sk_test_fixture")},
        )

    member, deposit = str(uuid4()), str(uuid4())
    now = int(time.time())
    refunds: list[str] = []
    failed = False
    cycle = 1
    paused = False

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal paused
        assert request.url.host == "api.stripe.com" and request.headers["Stripe-Version"]
        path = request.url.path
        form = parse_qs(request.content.decode(), keep_blank_values=True)

        def reply(**data: Any) -> httpx.Response:
            return httpx.Response(200, json={"livemode": False, **data})

        if path == "/v1/prices":
            assert request.url.params["expand[]"] == "data.product"
            item = {
                "id": "price_Gold",
                "billing_scheme": "per_unit",
                "product": {"name": "Monthly", "active": True},
                "currency": "usd",
                "active": True,
                "type": "recurring",
                "livemode": False,
                "recurring": {"interval": "month", "usage_type": "licensed"},
                "unit_amount": 1200,
            }
            return reply(
                data=[
                    item,
                    {**item, "id": "price_Other", "livemode": True},
                    {**item, "id": "price_Free", "unit_amount": 0},
                ],
                has_more=True,
            )
        if path == "/v1/checkout/sessions":
            ref = form["client_reference_id"][0]
            if ref == member:
                assert form["subscription_data[metadata][vox_order]"] == [member]
                assert form["allow_promotion_codes"] == ["true"]
            return reply(
                id="cs_" + ref.replace("-", ""),
                mode=form["mode"][0],
                status="open",
                client_reference_id=ref,
                url="https://checkout.stripe.com/c/pay/test",
            )
        charge: dict[str, Any] = dict(
            amount=1200, paid=True, captured=True, amount_refunded=0, disputed=False, created=now
        )
        reversal = dict(charge="ch_dep", amount=partial_amount or 1200, status="succeeded")
        if path.endswith(deposit.replace("-", "")):
            if refunds:
                charge.update(amount_refunded=partial_amount or 1200, refunds={"data": [reversal]})
            return reply(
                id=path.split("/")[-1],
                mode="payment",
                client_reference_id=deposit,
                payment_status="paid",
                status="complete",
                amount_total=1200,
                payment_intent={"latest_charge": {"id": "ch_dep", "currency": "usd", **charge}},
            )
        if path == "/v1/refunds":
            refunds.append(request.headers["Idempotency-Key"])
            assert form == {
                "charge": ["ch_dep"],
                **({"amount": [str(partial_amount)]} if partial_amount else {}),
            }
            if len(refunds) == 1:
                raise httpx.ReadTimeout("response lost")
            return httpx.Response(200, json=reversal)
        if path == "/v1/subscriptions/sub_one":
            paused = "pause_collection[behavior]" in form
            return reply(id="sub_one")
        if path.endswith(member.replace("-", "")):
            return reply(
                id=path.split("/")[-1],
                mode="subscription",
                status="complete",
                client_reference_id=member,
                subscription={
                    "id": "sub_one",
                    "customer": "cus_one",
                    "metadata": {"vox_order": member},
                    "status": "past_due" if failed else "active",
                    "latest_invoice": f"in_{cycle}",
                    "pause_collection": {"behavior": "void"} if paused else None,
                },
            )
        if path == f"/v1/invoices/in_{cycle}":
            assert request.url.params["expand[]"] == "payments"
            return reply(
                id=f"in_{cycle}",
                customer="cus_one",
                billing_reason="subscription_cycle",
                parent={"subscription_details": {"subscription": "sub_one"}},
                status="open" if failed else "paid",
                hosted_invoice_url="https://invoice.stripe.com/i/test",
                lines={
                    "data": [
                        {
                            "period": {
                                "start": now + (cycle - 2) * 3600,
                                "end": now + (cycle - 1) * 3600,
                            },
                            "pricing": {"price_details": {"price": "price_Gold"}},
                            "quantity": 1,
                        }
                    ]
                },
                amount_paid=1200,
                amount_remaining=0,
                payments={
                    "data": [
                        {
                            "status": "paid",
                            "amount_paid": 1200,
                            "payment": {"payment_intent": "pi_one"},
                        }
                    ]
                },
            )
        assert path == "/v1/payment_intents/pi_one"
        return reply(id="pi_one", status="succeeded", latest_charge={"id": f"ch_{cycle}", **charge})

    monkeypatch.setattr("app.api.packages.connection", account)
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(AsyncClient, transport=httpx.MockTransport(provider))
    )
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test/api/v1/",
            headers=tenancy.a.headers,
        ) as client,
    ):
        app.state.settings = tenancy.settings.model_copy(
            update={"tenant_auth_public_origin": "https://example.test"}
        )
        url = f"patients/{clinic.patient_id}/packages"
        catalogue = await client.get("settings/checkout-prices")
        assert catalogue.status_code == 200
        assert [row["id"] for row in catalogue.json()["prices"]] == ["price_Gold"]
        assert catalogue.json()["next_price"] == "price_Free"
        body = {"price_id": "price_Dep", "order_id": deposit}
        assert (await client.post(url, json=body)).status_code == 404
        body["appointment_id"] = str(visit.id)
        assert (await client.post(url, json=body)).status_code == 200
        detail = f"{url}/{deposit}"
        paid = (await client.post(detail + "/refresh")).json()["purchase"]
        assert paid["status"] == "paid" and paid["remaining"] == 0
        duplicate = await client.post(url, json={**body, "order_id": str(uuid4())})
        assert duplicate.json()["purchase"]["id"] == deposit and not duplicate.json()["url"]
        assert (await client.post(detail + "/refund")).status_code == 409
        confirm: dict[str, Any] = {
            "confirmed": True,
            "updated_at": paid["updated_at"],
            "refund_amount": partial_amount,
        }
        assert (
            await client.post(detail + "/refund", json={**confirm, "refund_amount": 1201})
        ).status_code == 409
        assert (await client.post(detail + "/refund", json=confirm)).status_code == 503
        assert (await client.post(detail + "/refund", json=confirm)).status_code == 409
        retry = (await client.get(url)).json()["purchases"][0]
        assert retry["status"] == "refunding"
        confirm["updated_at"] = retry["updated_at"]
        assert (
            await client.post(detail + "/refund", json={**confirm, "refund_amount": 451})
        ).status_code == 409
        result = await client.post(detail + "/refund", json=confirm)
        assert result.json()["purchase"]["refund_amount"] == partial_amount
        assert result.json()["purchase"]["status"] == "refunded"
        assert len(refunds) == 2 and refunds[0] == refunds[1]

        start = await client.post(url, json={"price_id": "price_Gold", "order_id": member})
        assert start.status_code == 200, start.text
        detail = f"{url}/{member}"
        first = (await client.post(detail + "/refresh")).json()["purchase"]
        assert first["remaining"] == 3
        cycle = 2
        failed = True
        recover = (await client.post(detail + "/refresh")).json()
        assert recover["purchase"]["status"] == "past_due" and recover["url"].startswith(
            "https://invoice.stripe.com/"
        )
        failed = False
        event = json.dumps(
            {
                "type": "invoice.paid",
                "data": {
                    "object": {"parent": {"subscription_details": {"subscription": "sub_one"}}}
                },
            }
        ).encode()
        mac = hmac.digest(b"test", str(now).encode() + b"." + event, hashlib.sha256).hex()
        for _ in range(2):
            response = await client.post(
                f"http://test/webhooks/v1/stripe/{clinic.tenant_id}",
                headers={"stripe-signature": f"t={now},v1={mac}"},
                content=event,
            )
            assert response.status_code == 204, response.text
        current = (await client.post(detail + "/refresh")).json()["purchase"]
        assert current["remaining"] == 4 and current["status"] == "paid"
        for action, status in [("pause", "paused"), ("resume", "paid")]:
            confirmed = {"confirmed": True, "updated_at": current["updated_at"]}
            current = (await client.post(detail + "/" + action, json=confirmed)).json()["purchase"]
            assert current["status"] == status and current["remaining"] == 4


def test_billing_permissions_are_separate_from_settings() -> None:
    from dataclasses import replace

    from app.api.packages import authorize
    from app.auth.context import ActorType, RequestContext
    from app.auth.policies import Permission
    from app.core.errors import AuthorizationError
    from app.rbac.catalog import template_permissions

    desk = RequestContext(
        uuid4(),
        uuid4(),
        uuid4(),
        ActorType.USER,
        role_id=uuid4(),
        capabilities=template_permissions("front_desk"),
    )
    authorize(desk, Permission.PACKAGE_SELL)
    authorize(desk, Permission.PACKAGE_REDEEM)
    for right in [Permission.PACKAGE_SELL, Permission.PACKAGE_REDEEM]:
        with pytest.raises(AuthorizationError):
            authorize(replace(desk, capabilities=desk.capabilities - {right.value}), right)
    with pytest.raises(AuthorizationError):
        authorize(desk, Permission.SETTINGS_UPDATE)
