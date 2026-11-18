"""Twilio's own price read back for a call, its transfer leg and a text; number rental;
document search metered on a call and outside one. No real request is made."""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.core.settings import Settings
from app.knowledge.embeddings import EmbeddingKind, MeteredEmbedder
from app.platform.prices import number_country, number_type
from app.platform.reconcile import (
    NumberRental,
    UsageReconciler,
    _Claimed,  # pyright: ignore[reportPrivateUsage]
    _GiveUp,  # pyright: ignore[reportPrivateUsage]
    _Later,  # pyright: ignore[reportPrivateUsage]
    _Priced,  # pyright: ignore[reportPrivateUsage]
)
from app.voice.twilio import TwilioCredentials
from app.voice.usage import start_metering

ACCOUNT = "AC" + "9" * 32
CALL = "CA" + "1" * 32
LEG = "CA" + "2" * 32
TEXT = "SM" + "3" * 32


def claimed(kind: str, ref: str) -> _Claimed:
    return _Claimed(uuid4(), uuid4(), uuid4(), kind, ref, "platform", 1)


def reconciler() -> UsageReconciler:
    settings = Settings.model_construct()
    return UsageReconciler(None, settings, None)  # type: ignore[arg-type]


def account() -> TwilioCredentials:
    return TwilioCredentials(ACCOUNT, SecretStr("t" * 32))


def twilio(routes: dict[str, Any]) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        found = routes.get(request.url.path)
        if found is None:
            return httpx.Response(404, json={})
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(200, json=found)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


BASE = f"/2010-04-01/Accounts/{ACCOUNT}"


async def test_a_call_gets_twilios_price_and_its_transfer_leg() -> None:
    routes = {
        f"{BASE}/Calls/{CALL}.json": {
            "status": "completed",
            "duration": "95",
            "price": "-0.01700",
            "price_unit": "USD",
        },
        f"{BASE}/Calls.json": {
            "calls": [
                {
                    "sid": LEG,
                    "status": "completed",
                    "duration": "61",
                    "price": "-0.02800",
                    "price_unit": "USD",
                },
                # Staff who never picked up: Twilio has no price, and charges nothing.
                {"sid": "CA" + "4" * 32, "status": "no-answer", "duration": "0", "price": None},
            ]
        },
    }
    async with twilio(routes) as client:
        outcome = await reconciler()._call(client, account(), claimed("phone", CALL))  # pyright: ignore[reportPrivateUsage]
    assert isinstance(outcome, _Priced)
    assert (outcome.units, outcome.cost, outcome.currency) == (2, pytest.approx(0.017), "USD")
    [leg] = outcome.legs
    assert (leg.service, leg.ref, leg.units, leg.source) == ("twilio:transfer", LEG, 2, "provider")
    assert leg.cost == pytest.approx(0.028)


async def test_a_call_waits_while_twilio_has_no_price_and_stops_when_unknown() -> None:
    routes = {
        f"{BASE}/Calls/{CALL}.json": {"status": "completed", "duration": "30", "price": None},
    }
    async with twilio(routes) as client:
        waiting = await reconciler()._call(client, account(), claimed("phone", CALL))  # pyright: ignore[reportPrivateUsage]
        unknown = await reconciler()._call(client, account(), claimed("phone", LEG))  # pyright: ignore[reportPrivateUsage]
    assert isinstance(waiting, _Later) and isinstance(unknown, _GiveUp)


async def test_a_text_gets_twilios_price_and_a_failed_one_costs_nothing() -> None:
    routes: dict[str, Any] = {
        f"{BASE}/Messages/{TEXT}.json": {
            "status": "delivered",
            "num_segments": "2",
            "price": "-0.01580",
            "price_unit": "usd",
        }
    }
    async with twilio(routes) as client:
        outcome = await reconciler()._text(client, account(), claimed("text", TEXT))  # pyright: ignore[reportPrivateUsage]
    assert isinstance(outcome, _Priced)
    assert (outcome.units, outcome.cost, outcome.currency) == (2, pytest.approx(0.0158), "USD")

    routes[f"{BASE}/Messages/{TEXT}.json"] = {"status": "failed", "price": None}
    async with twilio(routes) as client:
        failed = await reconciler()._text(client, account(), claimed("text", TEXT))  # pyright: ignore[reportPrivateUsage]
    assert isinstance(failed, _Priced) and failed.cost == 0


async def test_number_rental_uses_twilios_monthly_price_for_the_kind_of_number() -> None:
    assert number_country("+14155550100") == "US" and number_country("+919812345678") == "IN"
    assert number_type("+18885550100") == "toll free" and number_type("+14155550100") == "local"
    asked: list[str] = []

    def pricing(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "price_unit": "USD",
                "phone_number_prices": [
                    {"number_type": "local", "base_price": "1.15", "current_price": "1.00"},
                    {"number_type": "toll free", "base_price": "2.15", "current_price": "2.15"},
                ],
            },
        )

    rental = NumberRental(
        None,  # type: ignore[arg-type]
        Settings.model_construct(),
        None,  # type: ignore[arg-type]
        transport=httpx.MockTransport(pricing),
    )
    assert await rental._monthly(account(), "US", "local") == (1.0, "USD")  # pyright: ignore[reportPrivateUsage]
    assert await rental._monthly(account(), "US", "toll free") == (2.15, "USD")  # pyright: ignore[reportPrivateUsage]
    # Read once a day per account and country.
    assert asked == ["/v1/PhoneNumbers/Countries/US"]
    assert await rental._monthly(None, "US", "local") is None  # pyright: ignore[reportPrivateUsage]


class FakeEmbedder:
    model = "openai/text-embedding-3-small"

    def __init__(self) -> None:
        self.last_tokens: int | None = 7

    async def embed(
        self, texts: list[str], *, kind: EmbeddingKind = "document"
    ) -> list[list[float]]:
        return [[0.0] for _ in texts]

    async def close(self) -> None:
        pass


async def test_document_search_is_kept_with_the_call_or_for_its_opener() -> None:
    tenant = uuid4()
    outside = MeteredEmbedder(FakeEmbedder(), "openrouter", "clinic")
    await outside.embed(["when are you open"], kind="query")
    [row] = outside.rows(tenant)
    assert (row.kind, row.service, row.units, row.paid_by, row.source) == (
        "embeddings",
        "openrouter:openai/text-embedding-3-small",
        7,
        "clinic",
        "measured",
    )
    assert row.cost == pytest.approx(7 * 0.02 / 1_000_000)
    assert outside.rows(tenant) == []

    async def on_a_call() -> None:
        meter = start_metering()
        inner = FakeEmbedder()
        inner.last_tokens = None
        embedder = MeteredEmbedder(inner, "openrouter", "platform")
        await embedder.embed(["abcdefgh"], kind="query")
        assert embedder.rows(tenant) == []
        assert meter.searched == {"openrouter:openai/text-embedding-3-small": 2}
        assert meter.searched_estimated == {"openrouter:openai/text-embedding-3-small"}

    import asyncio

    await asyncio.create_task(on_a_call())
