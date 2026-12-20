"""A call keeps the account that accepted it, including after a transfer."""

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

import httpx

from app.calls.service import CallContext
from app.core.settings import Settings


@dataclass(frozen=True)
class MediaStream:
    call: CallContext
    stream_id: str
    sequence: int
    resume: bool
    # Telnyx reports the call control ID on stop even for a legacy UUID CallSid.
    control_id: str = ""


class CallProvider(Protocol):
    @property
    def provider(self) -> str: ...

    @property
    def integration_id(self) -> UUID | None: ...

    @property
    def version_id(self) -> UUID | None: ...

    def instructions(
        self, settings: Settings, context: CallContext, *, resume: bool = False
    ) -> str: ...

    async def update(self, client: httpx.AsyncClient, sid: str, xml: str) -> httpx.Response: ...

    def start_stream(
        self,
        settings: Settings,
        tenant_id: UUID,
        call_id: UUID,
        connected: dict[str, Any],
        message: dict[str, Any],
        path: str,
    ) -> MediaStream: ...

    def inbound(self, stream: MediaStream, frame: dict[str, Any]) -> tuple[int, str]: ...

    def outbound(self, frame: dict[str, Any]) -> dict[str, Any]: ...
