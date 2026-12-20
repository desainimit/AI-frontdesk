"""Read-only provider checks for a submitted credential.

Each check calls a fixed provider host with a bounded timeout and no redirects. It proves
the credential is accepted now; it does not place a call, synthesize audio or spend budget.
Provider response bodies and exception text are never returned or logged.
"""

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote

import httpx

from app.ai.llm.models import DEFAULTS, JOB_FIELDS, JOBS, Job
from app.integrations.catalog import Purpose

OPENROUTER = "https://openrouter.ai/api/v1"
TELNYX_API = "https://api.telnyx.com/v2"
# What each job needs of a model's endpoints.
_NEEDS: dict[Job, str] = {
    "text": "tools",
    "voice": "tools",
    "backup": "tools",
    "quick": "structured_outputs",
}

Outcome = Literal["verified", "invalid", "unavailable"]


@dataclass(frozen=True)
class Verification:
    outcome: Outcome
    code: str


@dataclass(frozen=True)
class ProviderNumber:
    sid: str
    number: str


class ProviderUnavailableError(RuntimeError):
    """The provider could not be reached or answered unexpectedly."""


class ProviderVerifier(Protocol):
    async def verify(
        self,
        purpose: str,
        provider: str,
        account_identifier: str | None,
        config: Mapping[str, Any],
        secrets: Mapping[str, str],
    ) -> Verification: ...

    async def twilio_numbers(
        self, account_sid: str, secrets: Mapping[str, str], number: str | None = None
    ) -> list[ProviderNumber]: ...

    async def telnyx_numbers(
        self, account_id: str, secrets: Mapping[str, str], number: str | None = None
    ) -> list[ProviderNumber]: ...


async def provider_numbers(
    verifier: ProviderVerifier,
    provider: str,
    account: str,
    secrets: Mapping[str, str],
    number: str | None = None,
) -> list[ProviderNumber]:
    if provider == "twilio":
        return await verifier.twilio_numbers(account, secrets, number)
    if provider == "telnyx":
        return await verifier.telnyx_numbers(account, secrets, number)
    raise ProviderUnavailableError


VERIFIED = Verification("verified", "ok")
_REJECTED = {401, 403}


def _classify(status: int, *, missing: str | None = None) -> Verification:
    if status == 200:
        return VERIFIED
    if status in _REJECTED:
        return Verification("invalid", "credentials_rejected")
    if status == 404 and missing is not None:
        return Verification("invalid", missing)
    return Verification("unavailable", "provider_unavailable")


async def telnyx_routes(
    client: httpx.AsyncClient, application: str, profile: str, base: str | None = None
) -> Verification:
    """TeXML and messaging callbacks belong to shared resources, not the number."""
    for path, identifier, flag, callbacks in (
        (
            "texml_applications",
            application,
            "active",
            {"voice_url": "incoming", "status_callback": "status"},
        ),
        ("messaging_profiles", profile, "enabled", {"webhook_url": "sms"}),
    ):
        response = await client.get(f"{TELNYX_API}/{path}/{quote(identifier, safe='')}")
        result = _classify(response.status_code, missing="account_not_found")
        if result != VERIFIED:
            return result
        data = _data(response.json())
        if not isinstance(data, dict):
            return Verification("unavailable", "provider_unavailable")
        fields = cast(dict[str, Any], data)
        if fields.get("id") != identifier or fields.get(flag) is not True:
            return Verification("invalid", "account_not_active")
        if base and (
            any(fields.get(k) != f"{base}/webhooks/v1/telnyx/{v}" for k, v in callbacks.items())
            or (
                path == "texml_applications"
                and any(
                    str(fields.get(k)).lower() != "post"
                    for k in ("voice_method", "status_callback_method")
                )
            )
            or (path == "messaging_profiles" and str(fields.get("webhook_api_version")) != "2")
        ):
            return Verification("invalid", "webhooks_not_configured")
    return VERIFIED


class HttpProviderVerifier:
    def __init__(
        self, timeout_seconds: float = 8, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._timeout, self._transport = timeout_seconds, transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout, follow_redirects=False, transport=self._transport
        )

    async def verify(
        self,
        purpose: str,
        provider: str,
        account_identifier: str | None,
        config: Mapping[str, Any],
        secrets: Mapping[str, str],
    ) -> Verification:
        if purpose == Purpose.LLM and secrets.get("standby_api_key"):
            standby = await self.verify(
                purpose,
                provider,
                account_identifier,
                config,
                {"api_key": secrets["standby_api_key"]},
            )
            if standby != VERIFIED:
                return standby
        if provider == "language_router":
            if purpose not in {Purpose.STT, Purpose.TTS}:
                return Verification("invalid", "unsupported_provider")
            other = "deepgram" if purpose == Purpose.STT else "elevenlabs"
            if not secrets.get("speech_key") or not secrets.get(f"{other}_api_key"):
                return Verification("invalid", "credentials_rejected")
            azure = await self.verify(
                purpose, "azure_speech", None, config, {"speech_key": secrets["speech_key"]}
            )
            if azure.outcome != "verified":
                return azure
            return await self.verify(
                purpose, other, None, config, {"api_key": secrets[f"{other}_api_key"]}
            )
        if provider == "sarvam_router":
            if purpose not in {Purpose.STT, Purpose.TTS}:
                return Verification("invalid", "unsupported_provider")
            other = "deepgram" if purpose == Purpose.STT else "elevenlabs"
            if not secrets.get("sarvam_api_key") or not secrets.get(f"{other}_api_key"):
                return Verification("invalid", "credentials_rejected")
            # Both accounts, each checked as on its own; nothing is transcribed or spoken.
            sarvam = await _sarvam(secrets["sarvam_api_key"])
            if sarvam.outcome != "verified":
                return sarvam
            return await self.verify(
                purpose, other, None, config, {"api_key": secrets[f"{other}_api_key"]}
            )
        try:
            async with self._client() as client:
                if provider == "twilio":
                    return await self._twilio(client, account_identifier or "", secrets)
                if provider == "telnyx" and account_identifier:
                    client.headers["Authorization"] = f"Bearer {secrets['api_key']}"
                    # The account-scoped TeXML endpoint rejects another account's UUID.
                    account = quote(account_identifier, safe="")
                    response = await client.get(
                        f"{TELNYX_API}/texml/Accounts/{account}/Calls", params={"PageSize": 1}
                    )
                    accepted = _classify(response.status_code, missing="account_not_found")
                    if accepted != VERIFIED:
                        return accepted
                    return await telnyx_routes(
                        client, config["texml_application_id"], config["messaging_profile_id"]
                    )
                if provider == "stripe" and purpose == Purpose.PAYMENTS:
                    response = await client.get(
                        "https://api.stripe.com/v1/checkout/sessions",
                        params={"limit": 1},
                        headers={"Authorization": f"Bearer {secrets['api_key']}"},
                    )
                    return _classify(response.status_code)
                if provider == "deepgram":
                    response = await client.get(
                        "https://api.deepgram.com/v1/projects",
                        headers={"Authorization": f"Token {secrets['api_key']}"},
                    )
                    return _classify(response.status_code)
                if provider == "sarvam":
                    return await _sarvam(secrets["api_key"])
                if provider == "elevenlabs":
                    response = await client.get(
                        f"https://api.elevenlabs.io/v1/voices/{config['voice_id']}",
                        headers={"xi-api-key": secrets["api_key"]},
                    )
                    # ElevenLabs answers 400, not 404, for a voice the account does not have.
                    if response.status_code == 400:
                        return Verification("invalid", "voice_not_found")
                    # A restricted key may not list voices but still speak, which is all a
                    # call needs. Nothing to say costs nothing and proves it can.
                    if response.status_code == 401 and "missing_permissions" in response.text:
                        spoken = await client.post(
                            f"https://api.elevenlabs.io/v1/text-to-speech/{config['voice_id']}",
                            headers={"xi-api-key": secrets["api_key"]},
                            json={"text": "", "model_id": config.get("model_id")},
                        )
                        if spoken.status_code == 401:
                            return Verification("invalid", "missing_permissions")
                        return _classify(spoken.status_code, missing="voice_not_found")
                    return _classify(response.status_code, missing="voice_not_found")
                if provider == "azure_speech":
                    host = f"{config['region']}.api.cognitive.microsoft.com"
                    response = await client.post(
                        f"https://{host}/sts/v1.0/issueToken",
                        headers={
                            "Ocp-Apim-Subscription-Key": secrets["speech_key"],
                            "Content-Length": "0",
                        },
                    )
                    return _classify(response.status_code)
                if provider == "gemini" and purpose in {Purpose.LLM, Purpose.EMBEDDINGS}:
                    # Every model the connection will use, each looked up once.
                    models = (
                        {_job_model("gemini", config, job) for job in JOBS}
                        if purpose == Purpose.LLM
                        else {str(config["model"])}
                    )
                    for model in sorted(models):
                        response = await client.get(
                            "https://generativelanguage.googleapis.com/v1beta/models/"
                            + quote(model, safe=""),
                            headers={"x-goog-api-key": secrets["api_key"]},
                        )
                        # Google answers 400, not 401, for a key it does not recognise.
                        if response.status_code == 400:
                            return Verification("invalid", "credentials_rejected")
                        checked = _classify(response.status_code, missing="model_unavailable")
                        if checked is not VERIFIED:
                            return checked
                    return VERIFIED
                if provider == "openrouter" and purpose in {Purpose.LLM, Purpose.EMBEDDINGS}:
                    # Key information only: this request generates nothing and costs nothing.
                    response = await client.get(
                        "https://openrouter.ai/api/v1/key",
                        headers={"Authorization": f"Bearer {secrets['api_key']}"},
                    )
                    accepted = _classify(response.status_code)
                    if accepted is not VERIFIED or purpose == Purpose.EMBEDDINGS:
                        return accepted
                    return await _openrouter_models(client, config)
        except (httpx.HTTPError, KeyError, ValueError):
            return Verification("unavailable", "provider_unavailable")
        return Verification("invalid", "unsupported_provider")

    async def _twilio(
        self, client: httpx.AsyncClient, account_sid: str, secrets: Mapping[str, str]
    ) -> Verification:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}.json"
        response = await client.get(url, auth=httpx.BasicAuth(account_sid, secrets["auth_token"]))
        result = _classify(response.status_code, missing="account_not_found")
        if result.outcome != "verified":
            return result
        body = cast(dict[str, Any], response.json())
        if body.get("sid") != account_sid or body.get("status") != "active":
            return Verification("invalid", "account_not_active")
        if "api_key_sid" in secrets:
            keyed = await client.get(
                url, auth=httpx.BasicAuth(secrets["api_key_sid"], secrets["api_key_secret"])
            )
            if keyed.status_code in _REJECTED:
                return Verification("invalid", "api_key_rejected")
            if keyed.status_code != 200:
                return Verification("unavailable", "provider_unavailable")
        return VERIFIED

    async def twilio_numbers(
        self, account_sid: str, secrets: Mapping[str, str], number: str | None = None
    ) -> list[ProviderNumber]:
        """Numbers owned by the verified account; `number` narrows to one E.164 value."""
        params = {"PageSize": "100"}
        if number is not None:
            params["PhoneNumber"] = number
        user = secrets.get("api_key_sid", account_sid)
        password = secrets.get("api_key_secret", secrets["auth_token"])
        try:
            async with self._client() as client:
                response = await client.get(
                    "https://api.twilio.com/2010-04-01/Accounts/"
                    f"{account_sid}/IncomingPhoneNumbers.json",
                    params=params,
                    auth=httpx.BasicAuth(user, password),
                )
                if response.status_code != 200:
                    raise ProviderUnavailableError
                body = cast(dict[str, Any], response.json())
        except (httpx.HTTPError, ValueError):
            raise ProviderUnavailableError from None
        numbers: list[ProviderNumber] = []
        for item in cast(list[dict[str, Any]], body.get("incoming_phone_numbers") or []):
            sid, value = str(item.get("sid", "")), str(item.get("phone_number", ""))
            # Only this account's own resources; ignore anything malformed.
            if (
                item.get("account_sid") == account_sid
                and re.fullmatch(r"PN[0-9a-fA-F]{32}", sid)
                and re.fullmatch(r"\+[1-9][0-9]{7,14}", value)
            ):
                numbers.append(ProviderNumber(sid, value))
        return numbers

    async def telnyx_numbers(
        self, account_id: str, secrets: Mapping[str, str], number: str | None = None
    ) -> list[ProviderNumber]:
        """Telnyx scopes inventory to the bearer key. Only active lines may be bound."""
        params = {"filter[status]": "active", "page[size]": "100"}
        if number:
            # Inventory filters reject the '+' that appears in E.164 responses.
            params["filter[phone_number]"] = number.removeprefix("+")
        data: list[Any] = []
        try:
            async with asyncio.timeout(15), self._client() as client:
                for page in range(1, 21):
                    params["page[number]"] = str(page)
                    response = await client.get(
                        f"{TELNYX_API}/phone_numbers",
                        params=params,
                        headers={"Authorization": f"Bearer {secrets['api_key']}"},
                    )
                    if response.status_code != 200:
                        raise ProviderUnavailableError
                    body: dict[str, Any] = response.json()
                    if not isinstance(body["data"], list):
                        raise ProviderUnavailableError
                    data.extend(cast(list[Any], body["data"]))
                    if page >= int(body.get("meta", {}).get("total_pages", 1)):
                        break
                else:
                    raise ProviderUnavailableError
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, TimeoutError):
            raise ProviderUnavailableError from None
        numbers: list[ProviderNumber] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            fields = cast(dict[str, Any], item)
            sid, value = str(fields.get("id", "")), str(fields.get("phone_number", ""))
            if (
                fields.get("status") == "active"
                and re.fullmatch(r"[0-9]{1,20}", sid)
                and re.fullmatch(r"\+[1-9][0-9]{7,14}", value)
                and (number is None or value == number)
            ):
                numbers.append(ProviderNumber(sid, value))
        return numbers


async def _openrouter_models(client: httpx.AsyncClient, config: Mapping[str, Any]) -> Verification:
    """Every job's model can be used as the receptionist sends it: it is listed, takes
    what the job needs (tools, or a JSON schema for quick checks), and has an endpoint
    that keeps nothing of the conversation. Public lists only: nothing is generated or
    billed."""
    needs: dict[str, set[str]] = {}
    for job in JOBS:
        needs.setdefault(_job_model("openrouter", config, job), set()).add(_NEEDS[job])
    private = await client.get(f"{OPENROUTER}/endpoints/zdr")
    if private.status_code != 200:
        return Verification("unavailable", "provider_unavailable")
    zero_retention = {str(item.get("model_id")) for item in _items(_data(private.json())) if item}
    for model, wanted in sorted(needs.items()):
        author, _, slug = model.partition("/")
        response = await client.get(
            f"{OPENROUTER}/models/{quote(author, safe='')}/{quote(slug, safe='')}/endpoints"
        )
        checked = _classify(response.status_code, missing="model_unavailable")
        if checked is not VERIFIED:
            return checked
        listing: object = _data(response.json())
        endpoints = _items(
            cast(dict[str, Any], listing).get("endpoints") if isinstance(listing, dict) else None
        )
        supported: set[str] = set()
        for endpoint in endpoints:
            supported |= {str(name) for name in _items(endpoint.get("supported_parameters"))}
        if not endpoints:
            return Verification("invalid", "model_unavailable")
        if not wanted <= supported:
            return Verification("invalid", "model_missing_features")
        if model not in zero_retention:
            return Verification("invalid", "model_not_private")
    return VERIFIED


async def _sarvam(api_key: str) -> Verification:
    """Open Sarvam's live recognition and close it before any audio is sent: the key is
    checked, nothing is transcribed or billed."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

    url = "wss://api.sarvam.ai/speech-to-text-realtime/ws?language_code=hi-IN&sample_rate=8000"
    try:
        async with connect(
            url, additional_headers={"api-subscription-key": api_key}, open_timeout=8
        ) as socket:
            await socket.send('{"event": "end"}')
    except InvalidStatus as error:
        return _classify(error.response.status_code)
    except ConnectionClosed as error:
        # 1003: the key was refused or has no quota left.
        if error.rcvd is not None and error.rcvd.code == 1003:
            return Verification("invalid", "credentials_rejected")
        return VERIFIED
    except (WebSocketException, OSError, TimeoutError):
        return Verification("unavailable", "provider_unavailable")
    return VERIFIED


def _job_model(provider: str, config: Mapping[str, Any], job: Job) -> str:
    """The model a job will use: the one chosen, or the default for a job not chosen."""
    return str(config.get(JOB_FIELDS[job]) or DEFAULTS[provider][job])


def _data(body: object) -> Any:
    return cast(dict[str, Any], body).get("data") if isinstance(body, dict) else body


def _items(value: object) -> list[Any]:
    """A list from a provider's response, or empty for anything else."""
    return cast(list[Any], value) if isinstance(value, list) else []
