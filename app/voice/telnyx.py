"""Telnyx TeXML and signed media streams. No caller-controlled endpoints."""

import base64
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import SecretStr

from app.calls.service import CallContext
from app.core.settings import Settings
from app.integrations.catalog import UUID_PATTERN
from app.integrations.resolver import ResolvedIntegration, TenantIntegrationResolver
from app.voice.telephony import MediaStream

# TeXML exposes UUIDs and versioned call control IDs, depending on the application.
CALL_ID = re.compile(rf"(?:{UUID_PATTERN}|v[0-9]{{1,2}}:[A-Za-z0-9_-]{{16,250}})")


@dataclass(frozen=True)
class TelnyxCredentials:
    provider = "telnyx"
    account_id: str
    api_key: SecretStr = field(repr=False)
    public_key: str = field(repr=False)
    texml_application_id: str
    messaging_profile_id: str
    integration_id: UUID | None = None
    version_id: UUID | None = None
    bound_sid: str = ""

    @classmethod
    def from_settings(cls, settings: Settings) -> "TelnyxCredentials":
        return cls(
            settings.telnyx_account_id,
            settings.telnyx_api_key,
            settings.telnyx_public_key,
            settings.telnyx_texml_application_id,
            settings.telnyx_messaging_profile_id,
        )

    @classmethod
    def from_connection(cls, connection: ResolvedIntegration) -> "TelnyxCredentials":
        if connection.provider != "telnyx" or connection.purpose != "telephony":
            raise ValueError("Wrong phone connection")
        return cls(
            connection.account_identifier or "",
            connection.secret("api_key"),
            connection.secret("public_key").get_secret_value(),
            connection.config["texml_application_id"],
            connection.config["messaging_profile_id"],
            connection.integration_id,
            connection.version_id,
        )

    @classmethod
    async def for_line(
        cls,
        settings: Settings,
        resolver: TenantIntegrationResolver | None,
        tenant_id: UUID,
        integration_id: UUID | None,
    ) -> "TelnyxCredentials | None":
        if integration_id is None:
            return cls.from_settings(settings) if settings.platform_telnyx else None
        if resolver is not None:
            connection = await resolver.active(tenant_id, "telephony", "telnyx", fresh=True)
            if connection and connection.integration_id == integration_id:
                return cls.from_connection(connection)
        return None

    def valid_signature(self, headers: Mapping[str, str], body: bytes) -> bool:
        timestamp = headers.get("telnyx-timestamp", "")
        if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(time.time() - int(timestamp)) > 300:
            return False
        try:
            key = Ed25519PublicKey.from_public_bytes(
                base64.b64decode(self.public_key, validate=True)
            )
            signature = base64.b64decode(headers.get("telnyx-signature-ed25519", ""), validate=True)
            key.verify(signature, timestamp.encode("ascii") + b"|" + body)
        except (InvalidSignature, ValueError):
            return False
        return True

    def instructions(
        self, settings: Settings, context: CallContext, *, resume: bool = False
    ) -> str:
        base = settings.telephony_public_base_url
        path = f"/webhooks/v1/telnyx/{context.tenant_id}/{context.call_id}"
        root = Element("Response")
        SubElement(
            SubElement(root, "Connect"),
            "Stream",
            url=base.replace("https://", "wss://", 1) + path + ("/resume" if resume else "/media"),
            track="inbound_track",
            codec="PCMU",
            bidirectionalMode="rtp",
            bidirectionalCodec="PCMU",
            bidirectionalSamplingRate="8000",
            enableReconnect="false",
            statusCallback=base + path + "/status",
            statusCallbackMethod="POST",
        )
        SubElement(root, "Hangup")
        return tostring(root, encoding="unicode")

    def start_stream(
        self,
        settings: Settings,
        tenant_id: UUID,
        call_id: UUID,
        connected: dict[str, Any],
        message: dict[str, Any],
        path: str,
    ) -> MediaStream:
        start = message["start"]
        stream_id = message["stream_id"]
        control = start["call_control_id"]
        if (
            connected.get("event") != "connected"
            or connected.get("version") != "1.0.0"
            or message.get("event") != "start"
            or not re.fullmatch(UUID_PATTERN, stream_id)
            or not CALL_ID.fullmatch(control)
            or not self.bound_sid
            or self.bound_sid
            not in (control, start.get("call_leg_id"), start.get("call_session_id"))
            or UUID(start["user_id"]) != UUID(self.account_id)
            or start["media_format"] != {"encoding": "PCMU", "sample_rate": 8000, "channels": 1}
        ):
            raise ValueError("Invalid stream binding")
        return MediaStream(
            CallContext(tenant_id, call_id, self.bound_sid, uuid4()),
            stream_id,
            -1,
            path.endswith("/resume"),
            control,
        )

    def inbound(self, stream: MediaStream, frame: dict[str, Any]) -> tuple[int, str]:
        if frame.get("stream_id") != stream.stream_id:
            raise ValueError("Invalid stream")
        event = frame["event"]
        if event == "stop" and frame["stop"]["call_control_id"] != stream.control_id:
            raise ValueError("Invalid stop binding")
        # Sequence numbers may repeat across media and control frames. Only the
        # inbound audio chunk counter is used to discard late/duplicate audio.
        return int(frame["media"]["chunk"]) if event == "media" else 0, event

    def outbound(self, frame: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in frame.items() if key != "streamSid"}

    def call_url(self, sid: str) -> str:
        if not CALL_ID.fullmatch(sid) or not re.fullmatch(UUID_PATTERN, self.account_id):
            raise ValueError("Invalid provider call identifier")
        return f"https://api.telnyx.com/v2/texml/Accounts/{self.account_id}/Calls/{sid}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key.get_secret_value()}"}

    async def update(self, client: httpx.AsyncClient, sid: str, xml: str) -> httpx.Response:
        return await client.post(self.call_url(sid), headers=self.headers, data={"Texml": xml})
