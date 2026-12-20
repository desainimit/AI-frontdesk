"""Hosted Checkout. Only server-retrieved payment facts can issue credit."""

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.tenancy import Context, DatabaseDependency
from app.appointments.models import Appointment, SessionPurchase
from app.audit.models import AuditEvent
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, has_permission, require_permission
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import enter_tenant_scope
from app.core.errors import AuthorizationError, ConflictError, NotFoundError
from app.integrations.resolver import (
    IntegrationUnavailableError,
    ResolvedIntegration,
    TenantIntegrationResolver,
)
from app.integrations.stripe import (
    change_subscription,
    identifier,
    mapping,
    membership_payment,
    paid_time,
    refund,
    renew_benefits,
    request_stripe,
    single,
)
from app.integrations.stripe import checkout as stripe
from app.patients.models import Patient
from app.settings.schemas import SessionPack
from app.settings.store import load_settings

router = APIRouter(tags=["packages"])


class Purchase(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    service_id: UUID
    status: str
    credits: int
    remaining: int
    expires_at: datetime | None
    debit_no_show: bool
    kind: str
    additional_services: list[UUID]
    allow_refunds: bool
    rollover_limit: int
    cancel_at_end: bool
    deposit_for: UUID | None
    paid_amount: int | None = None
    currency: str | None = None
    refund_amount: int | None = None
    updated_at: datetime


class Account(BaseModel):
    options: list[SessionPack]
    purchases: list[Purchase]


class StartCheckout(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: UUID
    appointment_id: UUID | None = None
    price_id: str = Field(pattern=r"^price_[a-zA-Z0-9]{1,100}$")


class Checkout(BaseModel):
    purchase: Purchase
    url: str | None


def authorize(context: RequestContext, *permissions: Permission) -> None:
    require_permission(context, Permission.PATIENT_READ)
    if context.actor_type != ActorType.USER or not any(
        has_permission(context, right) for right in permissions
    ):
        raise AuthorizationError()


def audit(
    db: AsyncSession, order: SessionPurchase, action: str, context: RequestContext | None
) -> None:
    db.add(
        AuditEvent(
            tenant_id=order.tenant_id,
            actor_type=context.actor_type if context else ActorType.SYSTEM,
            actor_id=context.actor_id if context else None,
            request_id=context.request_id if context else uuid4(),
            action=f"package_{action}",
            resource_type="session_purchase",
            resource_id=order.id,
        )
    )


async def connection(
    request: Request, database: DatabaseDependency, tenant: UUID
) -> ResolvedIntegration:
    resolver = TenantIntegrationResolver(database.session_factory, request.app.state.settings)
    account = await resolver.active(tenant, "payments", fresh=True)
    if (
        not account
        or account.provider != "stripe"
        or (
            request.app.state.settings.deployed
            and not account.secret("api_key")
            .get_secret_value()
            .startswith(("sk_live_", "rk_live_"))
        )
    ):
        raise IntegrationUnavailableError()
    return account


class CheckoutPrice(BaseModel):
    id: str
    product: str
    currency: str
    amount: int
    interval: Literal["week", "month", "year", "day"] | None
    interval_count: int


class PricePage(BaseModel):
    prices: list[CheckoutPrice]
    next_price: str | None


@router.get("/api/v1/settings/checkout-prices")
async def checkout_prices(
    request: Request,
    context: Context,
    database: DatabaseDependency,
    after: str | None = Query(default=None, pattern=r"^price_[A-Za-z0-9]{1,100}$"),
) -> PricePage:
    require_permission(context, Permission.SETTINGS_UPDATE)
    if context.actor_type != ActorType.USER:
        raise AuthorizationError()
    async with database.session_factory.begin() as db:
        await enter_tenant_scope(db, context)
    account = await connection(request, database, context.tenant_id)
    live = account.secret("api_key").get_secret_value().startswith(("sk_live_", "rk_live_"))
    params = {"active": "true", "limit": "100", "expand[]": "data.product"}
    if after:
        params["starting_after"] = after
    page = await request_stripe(account, "prices", params=params)
    prices: list[CheckoutPrice] = []
    rows = page.get("data")
    if not isinstance(rows, list):
        raise IntegrationUnavailableError()
    cursor = None
    for raw in cast(list[object], rows):
        row = mapping(raw)
        cursor = identifier(row.get("id"), "price")
        product = mapping(row.get("product"))
        billing = mapping(row.get("recurring") or {})
        amount = row.get("unit_amount")
        if (
            row.get("livemode") is not live
            or row.get("active") is not True
            or product.get("active") is not True
            or row.get("billing_scheme") != "per_unit"
            or row.get("transform_quantity")
            or type(amount) is not int
            or amount <= 0
            or billing.get("usage_type", "licensed") != "licensed"
            or row.get("type") != ("recurring" if billing else "one_time")
        ):
            continue
        prices.append(
            CheckoutPrice(
                id=cursor,
                product=product["name"],
                amount=amount,
                currency=row["currency"],
                interval=billing.get("interval"),
                interval_count=billing.get("interval_count", 1),
            )
        )
    return PricePage(prices=prices, next_price=cursor if page.get("has_more") else None)


class BillingConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: Literal[True]
    refund_amount: int | None = Field(default=None, strict=True, gt=0, le=99999999)
    updated_at: datetime


def reconcile(order: SessionPurchase, data: dict[str, Any]) -> None:
    session_id = data.get("id")
    if (
        not isinstance(session_id, str)
        or not re.fullmatch(r"cs_[A-Za-z0-9_]{1,240}", session_id)
        or order.checkout_id not in (None, session_id)
        or data.get("mode") != ("subscription" if order.kind == "membership" else "payment")
        or data.get("client_reference_id") != str(order.id)
    ):
        raise IntegrationUnavailableError()
    order.checkout_id = session_id
    if order.status in ("blocked", "expired", "refunded", "ended"):
        return
    if data.get("status") == "expired" and order.status == "pending":
        order.status = "expired"
        return
    if order.kind == "membership":
        return
    if data.get("payment_status") != "paid" or data.get("status") != "complete":
        if order.status != "pending":
            raise IntegrationUnavailableError()
        if data.get("status") == "complete" and data.get("payment_status") == "unpaid":
            intent = data.get("payment_intent")
            if isinstance(intent, dict) and cast(dict[str, Any], intent).get("status") in {
                "canceled",
                "requires_payment_method",
            }:
                order.status = "expired"
        return
    intent = data.get("payment_intent")
    if not isinstance(intent, dict):
        raise IntegrationUnavailableError()
    raw = cast(dict[str, Any], intent).get("latest_charge")
    if not isinstance(raw, dict):
        raise IntegrationUnavailableError()
    charge = cast(dict[str, Any], raw)
    paid_at = paid_time(charge, data.get("amount_total"))
    charge_id = identifier(charge.get("id"), "ch")
    if order.charge_id not in (None, charge_id):
        raise IntegrationUnavailableError()
    if order.paid_amount is not None and order.paid_amount != charge["amount"]:
        raise IntegrationUnavailableError()
    currency = charge.get("currency")
    if currency is not None:
        if (
            not isinstance(currency, str)
            or not re.fullmatch("[a-z]{3}", currency)
            or order.currency not in (None, currency)
        ):
            raise IntegrationUnavailableError()
        order.currency = currency
    order.charge_id = charge_id
    order.paid_amount = charge["amount"]
    if order.status == "refunding":
        if charge.get("disputed") is not False:
            order.status = "blocked"
        elif charge.get("amount_refunded"):
            reversal = single(charge.get("refunds"))
            expected = order.refund_amount or order.paid_amount
            if (
                reversal.get("charge") != order.charge_id
                or reversal.get("amount") != expected
                or charge["amount_refunded"] != expected
            ):
                order.status = "blocked"
            elif reversal.get("status") == "succeeded":
                order.status, order.remaining = "refunded", 0
            elif reversal.get("status") not in ("pending", "requires_action"):
                order.status = "blocked"
        return
    if charge.get("amount_refunded") != 0 or charge.get("disputed") is not False:
        order.status = "blocked"
        return
    if order.status == "pending":
        order.paid_at = paid_at
        if order.kind != "deposit":
            order.expires_at = paid_at + timedelta(days=order.valid_days)
            order.remaining = order.credits
        order.status = "paid"


async def sync_order(
    request: Request,
    database: DatabaseDependency,
    account: ResolvedIntegration,
    order: SessionPurchase,
    context: RequestContext | None,
) -> Checkout:
    data = await stripe(account, order, request.app.state.settings.tenant_auth_public_origin)
    subscription = invoice = charge = None
    if order.kind == "membership" and data.get("status") == "complete":
        subscription = mapping(data.get("subscription"))
        invoice, charge = await membership_payment(account, order, subscription)
    async with database.session_factory.begin() as db:
        if context:
            await enter_tenant_scope(db, context)
        else:
            await set_tenant_scope(db, account.tenant_id)
        locked = await db.scalar(
            select(SessionPurchase)
            .where(SessionPurchase.tenant_id == account.tenant_id, SessionPurchase.id == order.id)
            .with_for_update()
        )
        if locked is None:
            raise NotFoundError()
        if locked.kind == "membership" and locked.updated_at != order.updated_at:
            raise ConflictError()
        before = (locked.status, locked.invoice_id, locked.cancel_at_end)
        reconcile(locked, data)
        url = (
            data.get("url") if locked.status == "pending" and data.get("status") == "open" else None
        )
        if (
            url
            and locked.deposit_for
            and not await db.scalar(
                select(Appointment.id).where(
                    Appointment.tenant_id == account.tenant_id,
                    Appointment.id == locked.deposit_for,
                    Appointment.status == "booked",
                    Appointment.starts_at > datetime.now(UTC),
                )
            )
        ):
            url = None
        host = "checkout.stripe.com"
        if subscription is not None and invoice is not None:
            renew_benefits(locked, subscription, invoice, charge)
            if locked.status == "past_due" and invoice.get("status") == "open":
                host = "invoice.stripe.com"
                url = invoice.get("hosted_invoice_url")
        if before != (locked.status, locked.invoice_id, locked.cancel_at_end):
            audit(db, locked, locked.status, context)
        if url is not None and (
            not isinstance(url, str)
            or urlsplit(url).scheme != "https"
            or urlsplit(url).netloc != host
        ):
            raise IntegrationUnavailableError()
        await db.flush()
        return Checkout(purchase=Purchase.model_validate(locked), url=url)


@router.get("/api/v1/patients/{patient_id}/packages")
async def packages(patient_id: UUID, context: Context, database: DatabaseDependency) -> Account:
    authorize(
        context, Permission.PACKAGE_SELL, Permission.PACKAGE_REDEEM, Permission.SETTINGS_UPDATE
    )
    async with database.session_factory.begin() as db:
        await enter_tenant_scope(db, context)
        rules = (await load_settings(db, context.tenant_id)).scheduling
        rows = await db.scalars(
            select(SessionPurchase)
            .where(
                SessionPurchase.tenant_id == context.tenant_id,
                SessionPurchase.patient_id == patient_id,
            )
            .order_by(SessionPurchase.created_at.desc())
            .limit(100)
        )
        return Account(
            options=[item for item in rules.packs if item.enabled]
            if has_permission(context, Permission.PACKAGE_SELL)
            else [],
            purchases=[Purchase.model_validate(row) for row in rows],
        )


@router.post("/api/v1/patients/{patient_id}/packages")
async def start_checkout(
    patient_id: UUID,
    command: StartCheckout,
    request: Request,
    context: Context,
    database: DatabaseDependency,
) -> Checkout:
    authorize(context, Permission.PACKAGE_SELL)
    account = await connection(request, database, context.tenant_id)
    async with database.session_factory.begin() as db:
        await enter_tenant_scope(db, context)
        person = await db.scalar(
            select(Patient)
            .where(
                Patient.id == patient_id,
                Patient.tenant_id == context.tenant_id,
                Patient.merged_into_id.is_(None),
            )
            .with_for_update()
        )
        if not person:
            raise NotFoundError()
        rules = (await load_settings(db, context.tenant_id)).scheduling
        plan = next(
            (item for item in rules.packs if item.price_id == command.price_id and item.enabled),
            None,
        )
        if not plan or (plan.kind == "deposit") != (command.appointment_id is not None):
            raise NotFoundError()
        if command.appointment_id:
            appointment = await db.scalar(
                select(Appointment)
                .where(
                    Appointment.id == command.appointment_id,
                    Appointment.tenant_id == context.tenant_id,
                    Appointment.patient_id == patient_id,
                    Appointment.service_id == plan.service_id,
                    Appointment.status == "booked",
                    Appointment.starts_at > datetime.now(UTC),
                )
                .with_for_update()
            )
            if appointment is None:
                raise NotFoundError()
        existing = SessionPurchase.status == "pending"
        if plan.kind == "membership":
            existing = SessionPurchase.status.not_in(("expired", "ended"))
        elif plan.kind == "deposit":
            existing = SessionPurchase.status.not_in(("expired", "refunded"))
        order = await db.scalar(
            select(SessionPurchase)
            .where(
                SessionPurchase.tenant_id == context.tenant_id,
                SessionPurchase.patient_id == patient_id,
                SessionPurchase.price_id == command.price_id,
                SessionPurchase.kind == plan.kind,
                SessionPurchase.deposit_for.is_not_distinct_from(command.appointment_id),
                (SessionPurchase.id == command.order_id) | existing,
            )
            .order_by((SessionPurchase.id == command.order_id).desc())
            .limit(1)
        )
        if not order:
            order = SessionPurchase(
                id=command.order_id,
                tenant_id=context.tenant_id,
                patient_id=patient_id,
                deposit_for=command.appointment_id,
                **plan.model_dump(exclude={"enabled"}),
                status="pending",
                remaining=0,
            )
            db.add(order)
            audit(db, order, "requested", context)
            try:
                await db.flush()
            except IntegrityError:
                raise ConflictError() from None
    return await sync_order(request, database, account, order, context)


@router.post("/api/v1/patients/{patient_id}/packages/{purchase_id}/{action}")
async def change_package(
    patient_id: UUID,
    purchase_id: UUID,
    action: Literal["refresh", "pause", "resume", "cancel", "renew", "refund"],
    request: Request,
    context: Context,
    database: DatabaseDependency,
    confirmation: BillingConfirmation | None = None,
) -> Checkout:
    if action == "refresh":
        authorize(context, Permission.SETTINGS_UPDATE, Permission.PACKAGE_SELL)
    else:
        authorize(context, Permission.SETTINGS_UPDATE)
    async with database.session_factory.begin() as db:
        await enter_tenant_scope(db, context)
        order = await db.scalar(
            select(SessionPurchase)
            .where(
                SessionPurchase.tenant_id == context.tenant_id,
                SessionPurchase.patient_id == patient_id,
                SessionPurchase.id == purchase_id,
            )
            .with_for_update()
        )
        if order is None:
            raise NotFoundError()
        if action != "refresh":
            if (order.kind == "membership" or action == "refund") and (
                not confirmation or confirmation.updated_at != order.updated_at
            ):
                raise ConflictError()
            if action == "refund":
                if (
                    not order.allow_refunds
                    or not order.charge_id
                    or order.kind == "membership"
                    or order.status not in {"paid", "paused", "refunding"}
                    or (order.kind == "package" and order.remaining != order.credits)
                ):
                    raise ConflictError()
                amount = confirmation.refund_amount if confirmation else None
                if amount is not None and (
                    order.kind != "deposit"
                    or not order.currency
                    or not order.paid_amount
                    or amount >= order.paid_amount
                ):
                    raise ConflictError()
                if order.status == "refunding" and order.refund_amount != amount:
                    raise ConflictError()
                if order.status != "refunding":
                    order.refund_amount = amount
                    order.status = "refunding"
                    order.refund_requested_at = datetime.now(UTC)
                    audit(db, order, "refund_requested", context)
                    await db.flush()
            elif order.kind == "membership":
                if not order.subscription_id or order.status not in {"paid", "past_due", "paused"}:
                    raise ConflictError()
                if action in ("pause", "resume") and order.status != (
                    "paid" if action == "pause" else "paused"
                ):
                    raise ConflictError()
                audit(db, order, action + "_requested", context)
            elif (
                order.kind == "package"
                and action in ("pause", "resume")
                and order.status in {"paused", "paid"}
            ):
                target = "paused" if action == "pause" else "paid"
                if order.status != target:
                    order.status = target
                    audit(db, order, action, context)
                    await db.flush()
                return Checkout(purchase=Purchase.model_validate(order), url=None)
            else:
                raise ConflictError()
    account = await connection(request, database, context.tenant_id)
    if action == "refund":
        await refund(account, order)
    elif action != "refresh":
        await change_subscription(account, order, action)
    return await sync_order(request, database, account, order, context)


def signed(body: bytes, header: str, secret: str) -> bool:
    fields = [item.strip().partition("=") for item in header.split(",")]
    timestamp = next((value for key, _, value in fields if key == "t"), "")
    if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(time.time() - int(timestamp)) > 300:
        return False
    expected = hmac.digest(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hex()
    return any(
        key == "v1" and hmac.compare_digest(value.encode(), expected.encode())
        for key, _, value in fields
    )


@router.post("/webhooks/v1/stripe/{tenant_id}", status_code=204)
async def stripe_webhook(
    tenant_id: UUID, request: Request, database: DatabaseDependency
) -> Response:
    header = request.headers.get("stripe-signature", "")
    if not header or len(header) > 2048:
        raise HTTPException(400)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 262144:
            raise HTTPException(413)
        body.extend(chunk)
    account = await connection(request, database, tenant_id)
    if not signed(bytes(body), header, account.secret("webhook_secret").get_secret_value()):
        raise HTTPException(400)
    try:
        event = json.loads(body)
        obj = event["data"]["object"]
        kind = event["type"]
        session_id = None
        if kind in {
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.expired",
            "checkout.session.async_payment_failed",
        }:
            session_id = identifier(obj["id"], "cs")
            predicate = SessionPurchase.id == UUID(str(obj["client_reference_id"]))
        elif kind in {
            "customer.subscription.updated",
            "customer.subscription.deleted",
            "customer.subscription.paused",
            "customer.subscription.resumed",
        }:
            predicate = SessionPurchase.subscription_id == identifier(obj["id"], "sub")
        elif kind in {
            "invoice.paid",
            "invoice.payment_failed",
            "invoice.payment_action_required",
            "invoice.payment_succeeded",
            "invoice.voided",
            "invoice.marked_uncollectible",
        }:
            parent = mapping(obj.get("parent") or {})
            sub_id = mapping(parent.get("subscription_details") or {}).get(
                "subscription"
            ) or obj.get("subscription")
            if not sub_id:
                return Response(status_code=204)
            predicate = SessionPurchase.subscription_id == identifier(sub_id, "sub")
        elif kind in {
            "charge.refunded",
            "charge.dispute.created",
            "refund.updated",
            "refund.failed",
        }:
            charge = obj["id"] if kind == "charge.refunded" else obj["charge"]
            predicate = SessionPurchase.charge_id == identifier(charge, "ch")
        else:
            return Response(status_code=204)
    except (ValueError, TypeError, KeyError, AttributeError, IntegrationUnavailableError):
        raise HTTPException(400) from None
    async with database.session_factory.begin() as db:
        await set_tenant_scope(db, tenant_id)
        order = await db.scalar(
            select(SessionPurchase).where(SessionPurchase.tenant_id == tenant_id, predicate)
        )
        if order is None:
            return Response(status_code=204)
        if session_id and order.checkout_id != session_id:
            raise HTTPException(409)
    await sync_order(request, database, account, order, None)
    return Response(status_code=204)
