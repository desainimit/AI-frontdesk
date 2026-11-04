from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, Numeric, String, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.types import IdentityMixin


class AiTurn(IdentityMixin, Base):
    """One reply of the assistant: what it cost, how fast it was and how it ended.

    Numbers and names only; never what was said.
    """

    __tablename__ = "ai_turns"
    __table_args__ = (
        CheckConstraint("channel IN ('voice', 'sms', 'test')", name="channel_allowed"),
        Index("ix_ai_turns_tenant_created", "tenant_id", "created_at"),
        Index("ix_ai_turns_call", "call_id"),
        Index("ix_ai_turns_conversation", "conversation_id"),
    )
    tenant_id: Mapped[UUID]
    channel: Mapped[str] = mapped_column(String(10))
    call_id: Mapped[UUID | None]
    conversation_id: Mapped[UUID | None]
    model: Mapped[str] = mapped_column(String(100), default="", server_default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Milliseconds until the first words were ready; empty when nothing was said.
    first_text_ms: Mapped[int | None] = mapped_column(Integer)
    # On a call: from the end of the caller's words to the first sound of the reply.
    first_audio_ms: Mapped[int | None] = mapped_column(Integer)
    # On a call: the caller spoke over this reply.
    interrupted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    total_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    steps: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tools: Mapped[list[Any]] = mapped_column(JSONB, default=list, server_default="[]")
    # answered, confirmation, safety, handoff, unavailable, blocked, interrupted
    outcome: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(String(40))
    # Of input_tokens, those read from the provider's cache at a lower price.
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # US dollars for the reply, and for the quick checks that ran beside it.
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0, server_default="0")
    checks_cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0, server_default="0")
    # The endpoint that served the reply, when the provider says (such as "Google").
    served_by: Mapped[str] = mapped_column(String(60), default="", server_default="")


class CallUsage(IdentityMixin, Base):
    """What one call used of one paid service: speech heard, words spoken, phone minutes.

    Priced when the call ends at that day's list price, in the currency the provider
    bills in; no price means none is known. Numbers only, never what was said.
    """

    __tablename__ = "call_usage"
    __table_args__ = (
        CheckConstraint("kind IN ('recognition', 'voice', 'phone')", name="kind_allowed"),
        CheckConstraint("currency IN ('USD', 'INR')", name="currency_allowed"),
        Index("ix_call_usage_tenant_created", "tenant_id", "created_at"),
        Index("ix_call_usage_call", "call_id"),
    )
    tenant_id: Mapped[UUID]
    call_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(12))
    # A key of app/platform/prices.py, e.g. "deepgram:nova-3:multi" or "twilio:local".
    service: Mapped[str] = mapped_column(String(60))
    # Seconds of audio for recognition, characters for a voice, started minutes for phone.
    units: Mapped[float] = mapped_column(Numeric(14, 2))
    cost: Mapped[float | None] = mapped_column(Numeric(14, 6))
    currency: Mapped[str] = mapped_column(String(3), default="USD", server_default="USD")
