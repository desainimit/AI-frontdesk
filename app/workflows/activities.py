"""Database effects of job intents, run by the worker under its restricted login."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import SUMMARY_OUTCOME, AiTurn
from app.calls.models import Call, PhoneNumber
from app.conversation.redaction import redact_transcript
from app.core.database.rls import set_tenant_scope
from app.events.store import verify_worker_role
from app.postcall.models import CallTranscript, PostCallReport
from app.postcall.schemas import PostCallInput, analyze_post_call
from app.tickets.service import open_ticket
from app.workflows.intent import WorkflowRequest
from app.workflows.missed import follow_up_missed_call, was_missed

logger = logging.getLogger(__name__)

# (tenant, call, transcript, facts) -> the summary, what it cost, the model, who paid;
# None when there is no model account. Raises when the model fails.
Summarizer = Callable[
    [UUID, UUID, list[dict[str, str]], dict[str, Any]],
    Awaitable[tuple[str, Any, str, str] | None],
]

FOLLOW_UPS = {
    "human_review": "A call needs someone to look at it",
    "appointment_followup": "An appointment request from a call was not finished",
}


class WorkflowActivities:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], summarize: Summarizer | None = None
    ) -> None:
        self.sessions = sessions
        # Writes the summary staff read; without it the report quotes the call.
        self.summarize = summarize

    async def record_post_call(self, request: WorkflowRequest) -> str:
        """Write the report once. "pending" means the transcript may still arrive."""
        tenant_id, call_id = UUID(request.tenant_id), UUID(request.resource_id)
        async with self.sessions.begin() as session:
            await verify_worker_role(session)
            await set_tenant_scope(session, tenant_id)
            call = (
                await session.execute(
                    select(Call.status, Call.ended_at, Call.caller_number, PhoneNumber.number)
                    .join(PhoneNumber, PhoneNumber.id == Call.phone_number_id, isouter=True)
                    .where(Call.tenant_id == tenant_id, Call.id == call_id)
                )
            ).one_or_none()
            if call is None or call.ended_at is None:
                raise ValueError("Call is not complete")
            raw_snapshot = await session.scalar(
                select(CallTranscript.snapshot).where(
                    CallTranscript.tenant_id == tenant_id, CallTranscript.call_id == call_id
                )
            )
            if raw_snapshot is None and datetime.now(UTC) < call.ended_at + timedelta(seconds=30):
                return "pending"
            snapshot = PostCallInput.model_validate(raw_snapshot) if raw_snapshot else None
            analysis = analyze_post_call(call.status, snapshot)
            done = await session.scalar(
                select(PostCallReport.id).where(
                    PostCallReport.tenant_id == tenant_id, PostCallReport.call_id == call_id
                )
            )
            status, ended_at = call.status, call.ended_at
            caller, line = call.caller_number, call.number
        if done is not None:
            return "recorded"
        # Asked of the model with no transaction open: it may take seconds.
        summary, written = analysis.summary, None
        if self.summarize is not None and snapshot is not None and snapshot.turns:
            facts = {
                "call": status,
                "bookings_made": snapshot.bookings,
                "last_appointment_change": snapshot.appointment_action,
                "its_result": snapshot.appointment_status,
                "safety": snapshot.safety_decision,
            }
            # Emails, numbers and codes are taken out before the model reads them.
            lines = [
                {"speaker": turn.speaker, "text": redact_transcript(turn.text)[:600]}
                for turn in snapshot.turns
            ]
            try:
                written = await self.summarize(tenant_id, call_id, lines, facts)
            except Exception as error:
                logger.warning(
                    "call_summary_failed",
                    extra={"call_id": str(call_id), "error_type": type(error).__name__},
                )
            if written is not None:
                # And out of what it wrote, whatever it was told.
                summary = redact_transcript(written[0])[:1200]
        async with self.sessions.begin() as session:
            await verify_worker_role(session)
            await set_tenant_scope(session, tenant_id)
            if written is not None:
                _, usage, model, paid_by = written
                # What the summary cost, with the call's other AI use; not a reply.
                # A plain insert: reading the row back would meet the platform's read rule.
                await session.execute(
                    insert(AiTurn).values(
                        tenant_id=tenant_id,
                        channel="voice",
                        call_id=call_id,
                        model=model[:100],
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        cached_tokens=usage.cached_tokens,
                        cost_usd=round(usage.cost_usd, 6),
                        total_ms=0,
                        steps=1,
                        tools=[],
                        outcome=SUMMARY_OUTCOME,
                        paid_by=paid_by,
                    )
                )
            inserted = await session.scalar(
                insert(PostCallReport)
                .values(
                    tenant_id=tenant_id,
                    call_id=call_id,
                    call_ended_at=ended_at,
                    summary=summary,
                    outcome=analysis.outcome.model_dump(mode="json"),
                    transcript_digest=analysis.transcript_digest,
                    turn_count=analysis.turn_count,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "call_id"])
                .returning(PostCallReport.id)
            )
            if inserted is not None and analysis.outcome.follow_up is not None:
                # Reuse the live handoff key, retaining separate tickets for distinct causes.
                reason = "follow-up"
                if snapshot:
                    if snapshot.safety_decision == "emergency_protocol":
                        reason = "emergency"
                    elif snapshot.transfer_attempted:
                        reason = "requested"
                    elif snapshot.failed_reply:
                        reason = "unavailable"
                await open_ticket(
                    session,
                    tenant_id,
                    source="call",
                    subject=FOLLOW_UPS[analysis.outcome.follow_up],
                    description=summary,
                    call_id=call_id,
                    priority="urgent"
                    if reason == "emergency"
                    else "normal"
                    if reason == "follow-up"
                    else "high",
                    dedupe_key=f"call:{call_id}:{reason}",
                )
            if inserted is not None and caller and was_missed(snapshot):
                await follow_up_missed_call(session, tenant_id, call_id, caller, line, ended_at)
            return "recorded"
