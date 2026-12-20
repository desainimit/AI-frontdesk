"""Stripe Checkout and Billing. Never use webhook amounts as proof of payment."""

import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx

from app.appointments.models import SessionPurchase
from app.core.errors import ConflictError
from app.integrations.resolver import IntegrationUnavailableError, ResolvedIntegration

Payload = dict[str, Any]


def mapping(value: object) -> Payload:
    if not isinstance(value, dict):
        raise IntegrationUnavailableError()
    return cast(Payload, value)


def identifier(value: object, prefix: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(prefix + r"_[A-Za-z0-9_]{1,240}", value):
        raise IntegrationUnavailableError()
    return value


async def request_stripe(
    account: ResolvedIntegration,
    path: str,
    *,
    expand: str | None = None,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    key: str | None = None,
) -> Payload:
    secret = account.secret("api_key").get_secret_value()
    headers = {"Authorization": f"Bearer {secret}", "Stripe-Version": "2026-12-16.endive"}
    if data is not None:
        if not key:
            raise ConflictError()
        headers["Idempotency-Key"] = key
    try:
        async with httpx.AsyncClient(headers=headers, timeout=8, follow_redirects=False) as client:
            response = await client.request(
                "POST" if data is not None else "GET",
                f"https://api.stripe.com/v1/{path}",
                data=data,
                params={"expand[]": expand} if expand else params,
            )
            response.raise_for_status()
            payload = mapping(response.json())
    except (httpx.HTTPError, ValueError):
        raise IntegrationUnavailableError() from None
    # Refund objects have no livemode field. The charge is bound to a checked session.
    if path not in {"refunds", "prices"} and payload.get("livemode") is not secret.startswith(
        ("sk_live_", "rk_live_")
    ):
        raise IntegrationUnavailableError()
    return payload


async def checkout(account: ResolvedIntegration, order: SessionPurchase, origin: str) -> Payload:
    endpoint = "checkout/sessions"
    membership = order.kind == "membership"
    if order.checkout_id:
        return await request_stripe(
            account,
            f"{endpoint}/{identifier(order.checkout_id, 'cs')}",
            expand="subscription"
            if membership
            else (
                "payment_intent.latest_charge.refunds"
                if order.status == "refunding"
                else "payment_intent.latest_charge"
            ),
        )
    if not origin or datetime.now(UTC) - order.created_at > timedelta(hours=23):
        raise ConflictError()
    data = {
        "mode": "subscription" if membership else "payment",
        "line_items[0][price]": order.price_id,
        "line_items[0][quantity]": "1",
        "client_reference_id": str(order.id),
        "success_url": origin.rstrip("/") + "/",
        "cancel_url": origin.rstrip("/") + "/",
    }
    if order.allow_promotions:
        data["allow_promotion_codes"] = "true"
    if membership:
        data["subscription_data[metadata][vox_order]"] = str(order.id)
    return await request_stripe(account, endpoint, data=data, key=f"{order.tenant_id}:{order.id}")


async def refund(account: ResolvedIntegration, order: SessionPurchase) -> None:
    if not order.refund_requested_at or datetime.now(UTC) - order.refund_requested_at > timedelta(
        hours=23
    ):
        raise ConflictError()
    charge = identifier(order.charge_id, "ch")
    result = await request_stripe(
        account,
        "refunds",
        data={
            "charge": charge,
            **({"amount": str(order.refund_amount)} if order.refund_amount else {}),
        },
        key=f"refund:{order.tenant_id}:{order.id}",
    )
    if result.get("charge") != charge or result.get("status") not in ("succeeded", "pending"):
        raise IntegrationUnavailableError()


async def change_subscription(
    account: ResolvedIntegration,
    order: SessionPurchase,
    action: str,
) -> None:
    subscription = identifier(order.subscription_id, "sub")
    fields = {
        "pause": {"pause_collection[behavior]": "void"},
        "resume": {"pause_collection": ""},
        "cancel": {"cancel_at_period_end": "true"},
        "renew": {"cancel_at_period_end": "false"},
    }
    result = await request_stripe(
        account,
        f"subscriptions/{subscription}",
        data=fields[action],
        key=f"{order.tenant_id}:{order.id}:{action}:{order.updated_at.timestamp()}",
    )
    if result.get("id") != subscription:
        raise IntegrationUnavailableError()


def single(value: object) -> Payload:
    collection = mapping(value)
    rows = collection.get("data")
    if not isinstance(rows, list) or len(cast(list[Any], rows)) != 1 or collection.get("has_more"):
        raise IntegrationUnavailableError()
    return mapping(cast(list[Any], rows)[0])


async def membership_payment(
    account: ResolvedIntegration,
    order: SessionPurchase,
    subscription: Payload,
) -> tuple[Payload, Payload | None]:
    """Require one recurring price, one invoice line and one captured Stripe payment."""
    sub_id = identifier(subscription.get("id"), "sub")
    if order.subscription_id not in (None, sub_id) or mapping(subscription.get("metadata")).get(
        "vox_order"
    ) != str(order.id):
        raise IntegrationUnavailableError()
    invoice_id = identifier(subscription.get("latest_invoice"), "in")
    invoice = await request_stripe(account, f"invoices/{invoice_id}", expand="payments")
    if (
        invoice.get("id") != invoice_id
        or invoice.get("customer") != subscription.get("customer")
        or mapping(mapping(invoice.get("parent")).get("subscription_details")).get("subscription")
        != sub_id
    ):
        raise IntegrationUnavailableError()
    if invoice.get("status") != "paid":
        return invoice, None
    line = single(invoice.get("lines"))
    price = mapping(mapping(line.get("pricing")).get("price_details")).get("price")
    payment = single(invoice.get("payments"))
    if (
        price != order.price_id
        or line.get("quantity") != 1
        or invoice.get("billing_reason") not in {"subscription_create", "subscription_cycle"}
        or invoice.get("amount_remaining") != 0
        or payment.get("status") != "paid"
        or payment.get("amount_paid") != invoice.get("amount_paid")
    ):
        raise IntegrationUnavailableError()
    intent = identifier(mapping(payment.get("payment")).get("payment_intent"), "pi")
    data = await request_stripe(account, f"payment_intents/{intent}", expand="latest_charge")
    if data.get("id") != intent or data.get("status") != "succeeded":
        raise IntegrationUnavailableError()
    return invoice, mapping(data.get("latest_charge"))


def paid_time(charge: Payload, total: object) -> datetime:
    if (
        charge.get("paid") is not True
        or charge.get("captured") is not True
        or type(charge.get("created")) is not int
        or not 0 < charge["created"] <= time.time() + 300
        or type(charge.get("amount")) is not int
        or type(total) is not int
        or total <= 0
        or charge["amount"] != total
        or charge.get("amount_captured", total) != total
    ):
        raise IntegrationUnavailableError()
    return datetime.fromtimestamp(charge["created"], UTC)


def renew_benefits(
    order: SessionPurchase, subscription: Payload, invoice: Payload, charge: Payload | None
) -> None:
    order.subscription_id = identifier(subscription.get("id"), "sub")
    order.cancel_at_end = subscription.get("cancel_at_period_end") is True
    if order.status in {"ended", "blocked"}:
        return
    if subscription.get("status") in {"canceled", "incomplete_expired"}:
        order.status = "ended"
        return
    if subscription.get("pause_collection") or subscription.get("status") == "paused":
        order.status = "paused"
        return
    if not charge or subscription.get("status") != "active":
        order.status = "past_due"
        return
    paid = paid_time(charge, invoice.get("amount_paid"))
    if charge.get("amount_refunded") != 0 or charge.get("disputed") is not False:
        order.status = "blocked"
        return
    period = mapping(single(invoice.get("lines")).get("period"))
    start, end = period.get("start"), period.get("end")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 < start < end < 253402300800
        or start > time.time() + 300
    ):
        raise IntegrationUnavailableError()
    anchor = datetime.fromtimestamp(start, UTC)
    invoice_id = identifier(invoice.get("id"), "in")
    if order.invoice_id != invoice_id:
        if order.period_start and anchor <= order.period_start:
            raise ConflictError()
        carry = min(order.remaining, order.rollover_limit) if order.expires_at == anchor else 0
        order.remaining = order.credits + carry
        order.invoice_id = invoice_id
        order.period_start = anchor
        order.expires_at = datetime.fromtimestamp(end, UTC)
        order.charge_id = identifier(charge.get("id"), "ch")
        order.paid_at = paid
    order.status = "paid"
