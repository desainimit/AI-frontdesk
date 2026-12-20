"""Persist a verified text before acknowledging it and scheduling a reply."""

import asyncio
from typing import Literal
from uuid import UUID

from fastapi import FastAPI

from app.ai.runtime import AssistantRuntime
from app.core.database.session import Database
from app.messaging.recovery import answer_soon
from app.messaging.service import InboundTexts
from app.platform.prices import text_segments
from app.voice.usage import record_usage, text_row

TEXTS_PER_SENDER_PER_MINUTE = 20
E164 = r"\+[1-9][0-9]{7,14}"


async def receive_text(
    app: FastAPI,
    database: Database,
    tenant_id: UUID,
    to: str,
    sender: str,
    body: str,
    sid: str,
    via: Literal["sms", "whatsapp"],
    *,
    provider: Literal["twilio", "telnyx"],
    integration_id: UUID | None,
    segments: int | None,
    priced: tuple[float, str] | None = None,
) -> None:
    received = await InboundTexts(database.session_factory).receive(
        tenant_id, to, sender, body, sid, via
    )
    await record_usage(
        database.session_factory,
        tenant_id,
        [
            text_row(
                tenant_id,
                "in",
                to,
                segments if segments is not None else text_segments(body),
                sid,
                "clinic" if integration_id else "platform",
                provider=provider,
                priced=priced,
            )
        ],
    )
    assistant = getattr(app.state, "assistant", None)
    if received.answer and isinstance(assistant, AssistantRuntime):
        pending: set[asyncio.Task[None]] = app.state.text_turns
        task = asyncio.create_task(answer_soon(assistant, tenant_id, received.conversation_id))
        pending.add(task)
        task.add_done_callback(pending.discard)
