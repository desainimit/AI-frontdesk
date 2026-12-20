from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.api.packages import reconcile, stripe
from app.appointments.models import SessionPurchase
from app.core.errors import ConflictError
from app.integrations.resolver import IntegrationUnavailableError, ResolvedIntegration


def purchase() -> SessionPurchase:
    return SessionPurchase(
        id=uuid4(),
        tenant_id=uuid4(),
        patient_id=uuid4(),
        service_id=uuid4(),
        name="Consultation",
        credits=3,
        remaining=0,
        valid_days=90,
        price_id="price_Valid",
        created_at=datetime.now(UTC),
        status="pending",
    )


async def test_stripe_contract_and_replayed_checkout_key(monkeypatch: pytest.MonkeyPatch) -> None:
    order = purchase()
    account = ResolvedIntegration(
        order.tenant_id,
        uuid4(),
        uuid4(),
        "stripe",
        "payments",
        "primary",
        None,
        {},
        {"api_key": SecretStr("rk_test_fixture")},
    )
    keys: list[str] = []
    live = False

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.stripe.com"
        if request.method == "POST":
            assert request.url.path == "/v1/checkout/sessions"
            keys.append(request.headers["Idempotency-Key"])
            assert parse_qs(request.content.decode()) == {
                "mode": ["payment"],
                "line_items[0][price]": ["price_Valid"],
                "line_items[0][quantity]": ["1"],
                "client_reference_id": [str(order.id)],
                "success_url": ["https://example.test/"],
                "cancel_url": ["https://example.test/"],
            }
        else:
            assert request.method == "GET"
            assert request.url.path == "/v1/checkout/sessions/cs_test_session"
            assert request.url.params["expand[]"] == "payment_intent.latest_charge"
        return httpx.Response(
            200,
            json={
                "id": "cs_test_session",
                "mode": "payment",
                "status": "open",
                "livemode": live,
                "client_reference_id": str(order.id),
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handle))
    )
    for _ in range(2):
        data = await stripe(account, order, "https://example.test/")
        assert data["id"] == "cs_test_session"
    assert keys == [f"{order.tenant_id}:{order.id}"] * 2
    order.created_at -= timedelta(days=1)
    with pytest.raises(ConflictError):
        await stripe(account, order, "https://example.test/")
    assert len(keys) == 2
    order.checkout_id = "cs_test_session"
    live = True
    with pytest.raises(IntegrationUnavailableError):
        await stripe(account, order, "https://example.test/")


def test_paid_credit_cannot_be_reissued_after_dispute_or_refund() -> None:
    for reversal in [{"amount_refunded": 1}, {"disputed": True}]:
        order = purchase()
        charge: dict[str, Any] = {
            "id": "ch_Example",
            "amount": 1000,
            "amount_refunded": 0,
            "paid": True,
            "captured": True,
            "disputed": False,
            "created": int(datetime.now(UTC).timestamp()),
        }
        data: dict[str, Any] = {
            "id": "cs_test_session",
            "mode": "payment",
            "status": "complete",
            "client_reference_id": str(order.id),
            "payment_status": "paid",
            "amount_total": 1000,
            "payment_intent": {"latest_charge": charge},
        }
        for invalid in [
            {"amount_total": 500},
            {"client_reference_id": str(uuid4())},
            {"payment_intent": {"latest_charge": {**charge, "id": None}}},
        ]:
            with pytest.raises(IntegrationUnavailableError):
                reconcile(order, data | invalid)
            assert order.remaining == 0
        reconcile(order, data)
        assert order.remaining == 3
        order.remaining -= 1
        charge.update(reversal)
        reconcile(order, data)
        assert order.status == "blocked"
        charge.update(amount_refunded=0, disputed=False)
        reconcile(order, data)
        assert order.status == "blocked" and order.remaining == 2


def test_only_terminal_checkout_failure_releases_a_pending_order() -> None:
    order = purchase()
    data: dict[str, Any] = {
        "id": "cs_test_session",
        "mode": "payment",
        "status": "complete",
        "client_reference_id": str(order.id),
        "payment_status": "unpaid",
        "payment_intent": {"status": "processing"},
    }
    reconcile(order, data)
    assert order.status == "pending" and order.remaining == 0
    data["payment_intent"] = {"status": "requires_payment_method"}
    reconcile(order, data)
    assert order.status == "expired" and order.remaining == 0
