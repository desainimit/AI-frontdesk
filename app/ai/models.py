from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database.base import Base
from app.core.database.types import IdentityMixin

# An AI turn that is a call's summary, written after it: its cost counts, but it is
# not a reply (not in reply counts, speeds or failures).
SUMMARY_OUTCOME = "summary"


class AiTurn(IdentityMixin, Base):
    """One reply of the assistant: what it cost, how fast it was and how it ended.

    Numbers and names only; never what was said.
    """

    __tablename__ = "ai_turns"
    __table_args__ = (
        CheckConstraint("channel IN ('voice', 'sms', 'test')", name="channel_allowed"),
        CheckConstraint("paid_by IN ('platform', 'clinic')", name="paid_by_allowed"),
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
    # On a call: final transcript to estimated first answer audio, excluding fillers.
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
    # Whose model account was billed: the platform's, or the clinic's own connection.
    paid_by: Mapped[str] = mapped_column(String(8), default="platform", server_default="platform")


USAGE_KINDS = ("recognition", "voice", "phone", "text", "number", "embeddings")
# measured: what this service sent, counted exactly, at the list price.
# estimate: the list price until the provider's own bill figure is read (see `ref`).
# provider: the provider's own figure for this use.
USAGE_SOURCES = ("measured", "estimate", "provider")


class CallUsage(IdentityMixin, Base):
    """What a clinic used of one paid service: speech heard, words spoken, phone minutes,
    texts, number rental and document search. Every use is kept, whoever pays for it.

    Priced at that day's list price in the currency the provider bills in; no price
    means none is known. Twilio uses are later replaced by Twilio's own price for them
    (app/platform/reconcile.py). Numbers only, never what was said.
    """

    __tablename__ = "call_usage"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('recognition', 'voice', 'phone', 'text', 'number', 'embeddings')",
            name="kind_allowed",
        ),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_allowed"),
        CheckConstraint("paid_by IN ('platform', 'clinic')", name="paid_by_allowed"),
        CheckConstraint("source IN ('measured', 'estimate', 'provider')", name="source_allowed"),
        Index("ix_call_usage_tenant_created", "tenant_id", "created_at"),
        Index("ix_call_usage_call", "call_id"),
        # One row per provider record: a call leg, a stream, a text, a number's day.
        Index(
            "uq_call_usage_ref",
            "tenant_id",
            "kind",
            "ref",
            unique=True,
            postgresql_where=text("ref IS NOT NULL"),
        ),
        Index(
            "ix_call_usage_check_after",
            "check_after",
            postgresql_where=text("check_after IS NOT NULL"),
        ),
    )
    tenant_id: Mapped[UUID]
    # Empty for a use outside a call: a text, a number's rental, indexing a document.
    call_id: Mapped[UUID | None]
    kind: Mapped[str] = mapped_column(String(12))
    # A key of app/platform/prices.py, e.g. "deepgram:nova-3:multi" or "twilio:local".
    service: Mapped[str] = mapped_column(String(60))
    # Seconds of audio for recognition, characters for a voice, started minutes for phone,
    # segments for a text, days for a number, tokens for document search.
    units: Mapped[float] = mapped_column(Numeric(14, 2))
    # Ten decimals: one document search costs a fraction of a millionth of a dollar.
    cost: Mapped[float | None] = mapped_column(Numeric(18, 10))
    currency: Mapped[str] = mapped_column(String(3), default="USD", server_default="USD")
    # Whose account was billed: the platform's, or the clinic's own connection.
    paid_by: Mapped[str] = mapped_column(String(8), default="platform", server_default="platform")
    source: Mapped[str] = mapped_column(String(10), default="measured", server_default="measured")
    # The provider's own ID for the use (a Twilio CallSid, StreamSid or MessageSid).
    ref: Mapped[str | None] = mapped_column(String(255))
    # When to read the provider's price again; empty once read or given up.
    check_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checks: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
