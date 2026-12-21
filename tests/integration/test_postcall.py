import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.ai.llm.base import ToolCall
from app.ai.session import Session
from app.ai.tools.toolbox import build_tools
from app.calls.models import PhoneNumber
from app.calls.service import CallService
from app.conversation.manager import ConversationStateManager
from app.core.database.rls import set_tenant_scope
from app.core.database.session import Database
from app.core.errors import NotFoundError
from app.notifications.models import OutboundMessage
from app.postcall.schemas import PostCallInput
from app.postcall.service import PostCallQueryService
from app.safety.handover_messages import handover_message
from app.settings.defaults import default_settings
from app.settings.schemas import SettingsSection
from app.settings.service import SettingsService
from app.tickets.models import TicketEvent
from app.tickets.service import TicketService, UpdateTicket, open_ticket
from app.workflows.activities import WorkflowActivities
from app.workflows.intent import WorkflowRequest
from app.workflows.models import WorkflowIntent
from app.workflows.runner import JobRunner
from app.workflows.store import WorkflowIntentStore
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


async def test_immediate_callback_followup_is_one_note_even_on_replay(
    tenancy: TenancyFixture,
) -> None:
    sessions = tenancy.database.session_factory
    tenant = tenancy.a.tenant_id
    phone = "+1" + str(uuid4().int)[:10]
    async with tenancy.admin.begin() as db:
        db.add(PhoneNumber(tenant_id=tenant, number=phone))
    calls = CallService(sessions)
    context = await calls.receive(phone, "CA" + uuid4().hex, uuid4())
    await calls.start(context, "MZ" + uuid4().hex)
    call_id = context.call_id
    state = ConversationStateManager.create_initial_state(call_id, tenant, context.provider_call_id)
    state.safety_state.transfer_attempted = True
    state.last_agent_response = handover_message("en", "message_taken")
    call = Session(
        tenant,
        call_id,
        "voice",
        uuid4(),
        default_settings("Test"),
        frozenset({"create_ticket"}),
        provider_call_id=state.call_state.telephony_call_id,
    )
    async with sessions.begin() as db:
        await set_tenant_scope(db, tenant)
        ticket = await open_ticket(
            db,
            tenant,
            source="call",
            subject="Call back",
            call_id=call_id,
            dedupe_key=f"call:{call_id}:requested",
        )
        number, identity = ticket.number, ticket.id
    registry, _, _ = build_tools(sessions, tenancy.settings)
    detail = ToolCall(
        "note", "create_ticket", {"subject": "Time preference", "details": "After six"}
    )
    other = Database(tenancy.settings)
    try:
        concurrent, _, _ = build_tools(other.session_factory, tenancy.settings)
        results = await asyncio.gather(
            registry.execute(call, state, detail), concurrent.execute(call, state, detail)
        )
    finally:
        await other.close()
    assert all(r["items"] == [{"ticket_number": number}] for r in results)
    async with sessions.begin() as db:
        await set_tenant_scope(db, tenant)
        notes = await db.scalars(
            select(TicketEvent.body).where(
                TicketEvent.ticket_id == identity, TicketEvent.kind == "note"
            )
        )
        assert list(notes) == ["Time preference\nAfter six"]
    tickets = TicketService(sessions)
    assert len(await tickets.list(tenancy.context(tenancy.a), 10, 0)) == 1
    assert await tickets.list(tenancy.context(tenancy.b), 10, 0) == []
    # A new urgent issue or a later independent message still opens its own ticket.
    urgent = ToolCall("urgent", "create_ticket", {"subject": "Urgent complaint", "urgent": True})
    await registry.execute(call, state, urgent)
    state.last_agent_response = "Anything else?"
    await registry.execute(call, state, detail)
    assert len(await tickets.list(tenancy.context(tenancy.a), 10, 0)) == 3


async def test_post_call_callback_race_opens_a_ticket_and_feeds_tenant_analytics(
    tenancy: TenancyFixture,
) -> None:
    assert isinstance(tenancy.settings.worker_database_url, SecretStr)
    number = "+1" + str(uuid4().int)[:10]
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=tenancy.a.tenant_id, number=number))
    calls = CallService(tenancy.database.session_factory)
    context = await calls.receive(number, "CA" + uuid4().hex, uuid4())
    # A provider callback can end the call before media cleanup saves the transcript.
    await calls.finish(context, "failed", "provider_failed")
    worker_settings = tenancy.settings.model_copy(
        update={"database_url": tenancy.settings.worker_database_url}
    )
    worker_db = Database(worker_settings)
    try:
        activities = WorkflowActivities(worker_db.session_factory)
        request = WorkflowRequest(str(context.tenant_id), str(context.call_id))
        assert await activities.record_post_call(request) == "pending"
        state = ConversationStateManager.create_initial_state(
            context.call_id, context.tenant_id, context.provider_call_id
        )
        ConversationStateManager.process_caller_utterance(state, "I need help at alice@example.com")
        state.append_transcript_turn("agent", "A staff member will follow up.")
        await calls.finish(
            context,
            "completed",
            "stream_stopped",
            post_call_input=PostCallInput.capture(state),
        )
        # The clinic asked for an email whenever something is passed to its team.
        settings = SettingsService(tenancy.database.session_factory)
        owner = tenancy.context(tenancy.a)
        notifications = (await settings.get(owner)).settings.notifications.model_dump(mode="json")
        notifications["recipients"] = ["frontdesk@clinic.test"]
        await settings.save(owner, SettingsSection.NOTIFICATIONS, notifications)
        assert await activities.record_post_call(request) == "recorded"
        assert await activities.record_post_call(request) == "recorded"
        query = PostCallQueryService(tenancy.database.session_factory)
        report = await query.report(tenancy.context(tenancy.a), context.call_id)
        assert report.outcome.call_status == "failed"
        assert report.outcome.follow_up == "human_review"
        assert "alice@example.com" not in report.summary
        with pytest.raises(NotFoundError):
            await query.report(tenancy.context(tenancy.b), context.call_id)
        # A call that needs a person becomes a ticket, opened by the worker.
        tickets = TicketService(tenancy.database.session_factory)
        waiting = await tickets.list(tenancy.context(tenancy.a), 10, 0)
        assert [(row.number, row.source, row.call_id) for row in waiting] == [
            (1, "call", context.call_id)
        ]
        assert await tickets.list(tenancy.context(tenancy.b), 10, 0) == []
        # The worker also queued the email about it: once, and without the caller's words.
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenancy.a.tenant_id)
            alerts = (
                await session.scalars(
                    select(OutboundMessage).where(
                        OutboundMessage.tenant_id == tenancy.a.tenant_id,
                        OutboundMessage.kind == "ticket_alert",
                    )
                )
            ).all()
        assert [(row.channel, row.recipient) for row in alerts] == [
            ("email", "frontdesk@clinic.test")
        ]
        assert "ticket #1" in (alerts[0].subject or "") and "alice" not in alerts[0].body
        today = datetime.now(UTC).date()
        analytics = await query.analytics(tenancy.context(tenancy.a), today, today)
        assert len(analytics) == 1
        assert analytics[0].total == 1 and analytics[0].needs_follow_up == 1
        assert await query.analytics(tenancy.context(tenancy.b), today, today) == []
        # Running the job again opens no second ticket for the same call.
        await activities.record_post_call(request)
        resolved = await tickets.update(
            tenancy.context(tenancy.a), waiting[0].id, UpdateTicket(status="resolved")
        )
        assert resolved.resolved_at is not None and resolved.events[-1].kind == "status"
        assert await tickets.list(tenancy.context(tenancy.a), 10, 0) == []
    finally:
        await worker_db.close()


async def test_worker_runs_the_post_call_job_enqueued_when_a_call_ends(
    tenancy: TenancyFixture,
) -> None:
    assert isinstance(tenancy.settings.worker_database_url, SecretStr)
    number = "+1" + str(uuid4().int)[:10]
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=tenancy.a.tenant_id, number=number))
    calls = CallService(tenancy.database.session_factory)
    context = await calls.receive(number, "CA" + uuid4().hex, uuid4())
    state = ConversationStateManager.create_initial_state(
        context.call_id, context.tenant_id, context.provider_call_id
    )
    ConversationStateManager.process_caller_utterance(state, "What are your opening hours?")
    state.append_transcript_turn("agent", "We open at nine.")
    await calls.finish(
        context, "completed", "stream_stopped", post_call_input=PostCallInput.capture(state)
    )
    worker_db = Database(
        tenancy.settings.model_copy(update={"database_url": tenancy.settings.worker_database_url})
    )
    try:
        sessions = worker_db.session_factory
        jobs = JobRunner(WorkflowIntentStore(sessions), WorkflowActivities(sessions))
        # The database is shared with other tests, so drain whatever else is queued.
        for _ in range(500):
            if not await jobs.process_one():
                break
        query = PostCallQueryService(tenancy.database.session_factory)
        report = await query.report(tenancy.context(tenancy.a), context.call_id)
        assert report.outcome.call_status == "completed" and report.turn_count == 2
        async with tenancy.admin.begin() as session:
            intent = await session.scalar(
                select(WorkflowIntent).where(WorkflowIntent.resource_id == context.call_id)
            )
        assert intent is not None and intent.kind == "post_call"
        assert intent.status == "dispatched" and intent.lease_token is None
    finally:
        await worker_db.close()


async def test_a_written_summary_replaces_the_quote_and_its_cost_is_kept(
    tenancy: TenancyFixture,
) -> None:
    """The report says what was wanted, done and left, from the model; no email or number
    gets through either way; its cost is kept with the call, not counted as a reply."""
    from app.ai.llm.base import Usage
    from app.ai.models import AiTurn

    number = "+1" + str(uuid4().int)[:10]
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=tenancy.a.tenant_id, number=number))
    calls = CallService(tenancy.database.session_factory)
    context = await calls.receive(number, "CA" + uuid4().hex, uuid4())
    state = ConversationStateManager.create_initial_state(
        context.call_id, context.tenant_id, context.provider_call_id
    )
    ConversationStateManager.process_caller_utterance(state, "Book my mother, mail me at a@b.co")
    state.append_transcript_turn("agent", "Done, she is booked for Monday at ten.")
    await calls.finish(
        context, "completed", "stream_stopped", post_call_input=PostCallInput.capture(state)
    )
    seen: list[tuple[list[dict[str, str]], dict[str, object]]] = []

    async def summarize(
        _tenant: object, _call: object, lines: list[dict[str, str]], facts: dict[str, object]
    ) -> tuple[str, Usage, str, str]:
        seen.append((lines, facts))
        return (
            "The caller booked their mother for Monday at ten. Write to a@b.co.\nStill to do: none",
            Usage(1200, 80, 0, 0.0004),
            "google/gemini-3.5-flash-lite",
            "platform",
        )

    worker_settings = tenancy.settings.model_copy(
        update={"database_url": tenancy.settings.worker_database_url}
    )
    worker_db = Database(worker_settings)
    try:
        activities = WorkflowActivities(worker_db.session_factory, summarize=summarize)
        request = WorkflowRequest(str(context.tenant_id), str(context.call_id))
        assert await activities.record_post_call(request) == "recorded"
        lines, facts = seen[0]
        assert "a@b.co" not in str(lines) and facts["call"] == "completed"
        report = await PostCallQueryService(tenancy.database.session_factory).report(
            tenancy.context(tenancy.a), context.call_id
        )
        assert report.summary.startswith("The caller booked their mother for Monday at ten.")
        assert "a@b.co" not in report.summary
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenancy.a.tenant_id)
            turns = (
                await session.scalars(select(AiTurn).where(AiTurn.call_id == context.call_id))
            ).all()
        assert [(turn.outcome, float(turn.cost_usd)) for turn in turns] == [("summary", 0.0004)]
        # A second run of the job writes nothing more, and asks the model nothing.
        assert await activities.record_post_call(request) == "recorded"
        assert len(seen) == 1
    finally:
        await worker_db.close()


async def test_a_caller_who_hung_up_without_a_word_is_called_back(
    tenancy: TenancyFixture,
) -> None:
    """A missed call: a ticket to call them back, and, for a clinic that turned it on, a
    text from the number they called. Once a day per number."""
    from app.tickets.models import Ticket

    number, caller = "+1" + str(uuid4().int)[:10], "+919800000009"
    async with tenancy.admin.begin() as session:
        session.add(PhoneNumber(tenant_id=tenancy.a.tenant_id, number=number))
    owner = tenancy.context(tenancy.a)
    settings = SettingsService(tenancy.database.session_factory)
    notifications = (await settings.get(owner)).settings.notifications.model_dump(mode="json")
    notifications["missed_call_text_enabled"] = True
    await settings.save(owner, SettingsSection.NOTIFICATIONS, notifications)

    calls = CallService(tenancy.database.session_factory)
    worker_settings = tenancy.settings.model_copy(
        update={"database_url": tenancy.settings.worker_database_url}
    )
    worker_db = Database(worker_settings)
    try:
        activities = WorkflowActivities(worker_db.session_factory)
        for _ in range(2):
            context = await calls.receive(number, "CA" + uuid4().hex, uuid4(), caller=caller)
            state = ConversationStateManager.create_initial_state(
                context.call_id, context.tenant_id, context.provider_call_id
            )
            state.append_transcript_turn("agent", "Thank you for calling. How may I help?")
            await calls.finish(
                context, "completed", "stream_stopped", post_call_input=PostCallInput.capture(state)
            )
            request = WorkflowRequest(str(context.tenant_id), str(context.call_id))
            assert await activities.record_post_call(request) == "recorded"
    finally:
        await worker_db.close()
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenancy.a.tenant_id)
        tickets = (
            await session.scalars(
                select(Ticket).where(
                    Ticket.tenant_id == tenancy.a.tenant_id,
                    Ticket.contact == caller,
                    Ticket.category == "missed_call",
                )
            )
        ).all()
        texts = (
            await session.scalars(
                select(OutboundMessage).where(
                    OutboundMessage.tenant_id == tenancy.a.tenant_id,
                    OutboundMessage.recipient == caller,
                    OutboundMessage.kind == "missed_call",
                )
            )
        ).all()
    assert len(tickets) == 1 and len(texts) == 1
    assert texts[0].sender == number and "missed your call" in texts[0].body
