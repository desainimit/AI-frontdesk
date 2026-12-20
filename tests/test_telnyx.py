"""Real signatures, offline HTTP transports and documented Telnyx frame shapes."""

import base64
import time
from dataclasses import replace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs
from uuid import uuid4
from xml.etree.ElementTree import fromstring

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.platform import get_platform_context
from app.api.tenancy import get_database
from app.calls.service import CallContext
from app.core.settings import Settings
from app.integrations.catalog import (
    InvalidIntegrationError,
    catalog_entries,
    platform_spec,
    spec_for,
    validate_secrets,
)
from app.integrations.verifiers import HttpProviderVerifier
from app.main import create_app
from app.platform.phones import (
    BuyNumber,
    NumberNotOwnedError,
    NumberOrderPendingError,
    NumberPriceChangedError,
    PlatformPhoneService,
)
from app.platform.policies import PlatformContext, PlatformRole
from app.safety.transfer import hang_up, transfer_call
from app.voice.telnyx import TelnyxCredentials
from app.voice.usage import PhoneUse, SpeechMeter, text_row, usage_rows
from tests.fakes import FakeDependency

KEY = Ed25519PrivateKey.generate()
PUBLIC = base64.b64encode(KEY.public_key().public_bytes_raw()).decode()
ACCOUNT = str(uuid4())
PROFILE = str(uuid4())
APP = "1234567890123456789"
CALL = "v3:" + "b" * 60
LINE = "+15550101001"
API_KEY = "test-key-" + "x" * 32


def telnyx_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "telnyx_api_key": SecretStr(API_KEY),
            "telnyx_public_key": PUBLIC,
            "telnyx_account_id": ACCOUNT,
            "telnyx_messaging_profile_id": PROFILE,
            "telnyx_texml_application_id": APP,
            "telephony_public_base_url": "https://phone.example.test",
        }
    )


def signature(body: bytes, age: int = 0) -> dict[str, str]:
    timestamp = str(int(time.time()) - age)
    signed = KEY.sign(timestamp.encode() + b"|" + body)
    return {
        "telnyx-timestamp": timestamp,
        "telnyx-signature-ed25519": base64.b64encode(signed).decode(),
    }


def test_config_and_signatures(settings: Settings) -> None:
    account = TelnyxCredentials.from_settings(telnyx_settings(settings))
    assert API_KEY not in repr(account)
    assert {v.provider for v in catalog_entries() if v.purpose == "telephony"} == {
        "twilio",
        "telnyx",
    }
    assert spec_for("telephony", "telnyx").slots == ("telnyx",)
    with pytest.raises(InvalidIntegrationError):
        platform_spec("telephony", "telnyx")
    with pytest.raises(InvalidIntegrationError):
        validate_secrets(
            spec_for("telephony", "telnyx"), {"api_key": API_KEY, "public_key": "!" * 44}
        )
    body = b"To=%2B15550101001&CallStatus=completed"
    assert account.valid_signature(signature(body), body)
    assert not account.valid_signature(signature(body), body + b" ")
    assert not account.valid_signature(signature(body, 301), body)
    assert not account.valid_signature(signature(body, -310), body)
    assert not account.valid_signature({"telnyx-timestamp": str(int(time.time()))}, body)


async def test_stream_and_transfer(settings: Settings) -> None:
    settings = telnyx_settings(settings)
    account = replace(TelnyxCredentials.from_settings(settings), bound_sid=CALL)
    context = CallContext(uuid4(), uuid4(), CALL, uuid4())
    stream = fromstring(account.instructions(settings, context)).find("Connect/Stream")
    assert stream is not None and stream.attrib["bidirectionalMode"] == "rtp"
    assert stream.attrib["bidirectionalCodec"] == "PCMU"
    url = stream.attrib["url"].encode()
    assert account.valid_signature(signature(url), url)
    assert not account.valid_signature(signature(url), url.replace(b"media", b"resume"))
    sid = str(uuid4())
    start = {
        "event": "start",
        "stream_id": sid,
        "sequence_number": "1",
        "start": {
            "call_control_id": CALL,
            "user_id": ACCOUNT,
            "media_format": {"encoding": "PCMU", "channels": 1, "sample_rate": 8000},
        },
    }
    opened = account.start_stream(
        settings,
        context.tenant_id,
        context.call_id,
        {"event": "connected", "version": "1.0.0"},
        start,
        "/media",
    )
    assert account.inbound(
        opened, {"event": "media", "stream_id": sid, "media": {"chunk": "3"}}
    ) == (3, "media")
    assert account.outbound({"event": "clear", "streamSid": sid}) == {"event": "clear"}
    with pytest.raises(ValueError):
        account.inbound(
            opened, {"event": "stop", "stream_id": sid, "stop": {"call_control_id": "other"}}
        )
    with pytest.raises(ValueError):
        replace(account, bound_sid=str(uuid4())).start_stream(
            settings,
            context.tenant_id,
            context.call_id,
            {"event": "connected", "version": "1.0.0"},
            start,
            "/media",
        )

    instructions: list[str] = []

    def update(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + API_KEY
        assert request.url.path == f"/v2/texml/Accounts/{ACCOUNT}/Calls/{CALL}"
        instructions.append(parse_qs(request.content.decode())["Texml"][0])
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(update)) as client:
        await transfer_call(
            settings,
            context,
            LINE,
            credentials=account,
            client=client,
            whisper_url="https://example.test/w",
            action_url="https://example.test/result",
        )
        await hang_up(settings, context, credentials=account, client=client)
    assert fromstring(instructions[0]).findtext("Dial/Number") == LINE
    assert fromstring(instructions[1]).find("Hangup") is not None


def test_usage_never_prices_telnyx_as_twilio() -> None:
    tenant = uuid4()
    rows = usage_rows(
        tenant,
        uuid4(),
        SpeechMeter(),
        PhoneUse(LINE, CALL, 42, str(uuid4()), 40, "clinic", "telnyx"),
    )
    assert {r.service for r in rows} == {"telnyx:line", "telnyx:stream"}
    assert all(r.cost is None for r in rows)
    row = text_row(
        tenant, "out", LINE, 1, str(uuid4()), "platform", provider="telnyx", priced=(0.01, "USD")
    )
    assert row.source == "provider" and row.cost == 0.01 and row.check_after is None


def test_telnyx_spain_number_search(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    responses = iter(
        [
            httpx.Response(200, json={"data": [{"phone_number": "+3491xxxxxxx"}]}),
            httpx.Response(403, json={"errors": [{"detail": "private provider details"}]}),
        ]
    )

    def search(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v2/available_phone_numbers"
        params = request.url.params
        assert params["filter[country_code]"] == "ES"
        assert params["filter[limit]"] == "20"
        assert "filter[phone_number][contains]" not in params
        assert params.get_list("filter[features][]") == ["voice", "sms"]
        assert "filter[best_effort]" not in params
        return next(responses)

    app = create_app(
        telnyx_settings(settings),
        database_factory=lambda _: FakeDependency(),
        redis_factory=lambda _: FakeDependency(),
    )
    app.dependency_overrides[get_database] = lambda: MagicMock(spec=["session_factory"])
    app.dependency_overrides[get_platform_context] = lambda: PlatformContext(
        uuid4(), uuid4(), uuid4(), PlatformRole.SUPER_ADMIN
    )
    app.state.provider_transport = httpx.MockTransport(search)
    path = "/api/v1/platform/phone-numbers/available?country=ES&provider=telnyx"
    with TestClient(app) as client:
        result = client.get(path)
        assert result.status_code == 200
        assert result.json() == []
        failure = client.get(path)
        assert failure.status_code == 503
        assert failure.json()["error"]["code"] == "phone_service_unavailable"
        logs = capsys.readouterr().out
        assert "telnyx_number_search_failed" in logs and '"status_code": 403' in logs
        assert "private provider details" not in logs + failure.text
        assert API_KEY not in logs + failure.text


async def test_inventory_order_and_callbacks(settings: Settings) -> None:
    settings = telnyx_settings(settings)
    ordered: list[str] = []
    base = settings.telephony_public_base_url + "/webhooks/v1/telnyx/"

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer " + API_KEY
        path = request.url.path
        if path == "/v2/available_phone_numbers":
            assert request.url.params.get_list("filter[features][]") == ["voice", "sms"]
            assert request.url.params["filter[best_effort]"] == "false"
            assert request.url.params["filter[phone_number][contains]"] == LINE[1:]
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "phone_number": LINE,
                            "features": [{"name": "voice"}, {"name": "sms"}],
                            "cost_information": {
                                "monthly_cost": "1.20",
                                "upfront_cost": "2.30",
                                "currency": "USD",
                            },
                        }
                    ]
                },
            )
        if path == "/v2/phone_numbers":
            if "filter[phone_number]" in request.url.params:
                assert request.url.params["filter[phone_number]"] == LINE[1:]
            elif request.url.params["page[number]"] == "1":
                return httpx.Response(200, json={"data": [], "meta": {"total_pages": 2}})
            return httpx.Response(
                200, json={"data": [{"phone_number": LINE, "id": "123", "status": "active"}]}
            )
        if path == "/v2/number_orders":
            ordered.append(path)
            return httpx.Response(200, json={"data": {"status": "pending"}})
        if path == f"/v2/texml_applications/{APP}":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "active": True,
                        "id": APP,
                        "voice_url": base + "incoming",
                        "status_callback": base + "status",
                        "voice_method": "POST",
                        "status_callback_method": "POST",
                    }
                },
            )
        if path == f"/v2/messaging_profiles/{PROFILE}":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "enabled": True,
                        "id": PROFILE,
                        "webhook_url": base + "sms",
                        "webhook_api_version": "2",
                    }
                },
            )
        if request.method == "PATCH":
            import json

            return httpx.Response(200, json={"data": json.loads(request.content)})
        assert path == f"/v2/texml/Accounts/{ACCOUNT}/Calls"
        return httpx.Response(200, json={"calls": []})

    transport = httpx.MockTransport(answer)
    verifier = HttpProviderVerifier(3, transport)
    result = await verifier.verify(
        "telephony",
        "telnyx",
        ACCOUNT,
        {"texml_application_id": APP, "messaging_profile_id": PROFILE},
        {"api_key": API_KEY, "public_key": PUBLIC},
    )
    assert result.outcome == "verified"
    assert (await verifier.telnyx_numbers(ACCOUNT, {"api_key": API_KEY}))[0].number == LINE
    phones = PlatformPhoneService(MagicMock(), settings, transport)
    assert (await phones.prove(LINE, "telnyx")).sid == "123"
    assert await phones.point_webhooks("123", "telnyx")
    quote = BuyNumber(
        provider="telnyx",
        tenant_id=uuid4(),
        number=LINE,
        country="US",
        monthly_price="1.20",
        upfront_cost="2.30",
        currency="USD",
    )
    with (
        patch("app.platform.phones.require_platform_permission"),
        patch.object(phones, "prove", side_effect=NumberNotOwnedError),
    ):
        actor = MagicMock(spec=PlatformContext)
        with pytest.raises(NumberPriceChangedError):
            await phones.buy(actor, quote.model_copy(update={"monthly_price": "0"}))
        with pytest.raises(NumberOrderPendingError):
            await phones.buy(actor, quote)
    assert ordered == ["/v2/number_orders"]
