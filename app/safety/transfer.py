"""Redirect a verified active phone call to the tenant's staff destination."""

import re
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx

from app.calls.service import CallContext
from app.core.settings import Settings
from app.voice.telephony import CallProvider
from app.voice.twilio import TwilioCredentials


class TransferError(RuntimeError):
    pass


def transfer_twiml(
    number: str, *, whisper_url: str | None = None, action_url: str | None = None
) -> str:
    """Ring the staff number. With `whisper_url`, whoever answers first hears who is
    calling and why (the caller hears ringing meanwhile); with `action_url`, a call
    nobody answers comes back to that address instead of ending."""
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
        raise ValueError("Invalid transfer destination")
    root = Element("Response")
    dial = {"timeout": "20", "answerOnBridge": "true"}
    if action_url:
        dial |= {"action": action_url, "method": "POST"}
    target = SubElement(root, "Dial", dial)
    SubElement(
        target, "Number", {"url": whisper_url, "method": "POST"} if whisper_url else {}
    ).text = number
    if not action_url:
        SubElement(
            root, "Say"
        ).text = "We could not connect you to staff. Please contact the business directly."
        SubElement(root, "Hangup")
    return tostring(root, encoding="unicode")


def whisper_twiml(line: str) -> str:
    root = Element("Response")
    SubElement(root, "Say").text = line
    return tostring(root, encoding="unicode")


async def transfer_call(
    settings: Settings,
    context: CallContext,
    number: str,
    *,
    client: httpx.AsyncClient | None = None,
    credentials: CallProvider | None = None,
    whisper_url: str | None = None,
    action_url: str | None = None,
) -> None:
    # The call is redirected on the account it was opened on: the tenant's own, or the
    # platform's.
    await _update_call(
        settings,
        context,
        transfer_twiml(number, whisper_url=whisper_url, action_url=action_url),
        client=client,
        credentials=credentials,
    )


async def hang_up(
    settings: Settings,
    context: CallContext,
    *,
    client: httpx.AsyncClient | None = None,
    credentials: CallProvider | None = None,
) -> None:
    """End the call from this side, after the receptionist has said goodbye."""
    await _update_call(
        settings, context, "<Response><Hangup/></Response>", client=client, credentials=credentials
    )


async def _update_call(
    settings: Settings,
    context: CallContext,
    twiml: str,
    *,
    client: httpx.AsyncClient | None,
    credentials: CallProvider | None,
) -> None:
    account = credentials or TwilioCredentials.from_settings(settings)
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=5, follow_redirects=False)
    try:
        response = await account.update(http, context.provider_call_id, twiml)
        if response.status_code not in {200, 201}:
            raise TransferError("Provider rejected call transfer")
    except httpx.HTTPError:
        raise TransferError("Provider call transfer failed") from None
    finally:
        if own_client:
            await http.aclose()
