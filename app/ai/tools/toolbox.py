"""Everything the receptionist can look up or ask for, assembled for one process."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.identity import ContactIdentity
from app.ai.session import Session
from app.ai.tools.appointments import (
    AppointmentFlow,
    AppointmentsInput,
    AvailabilityInput,
    BookInput,
    CancelInput,
    ConfirmInput,
    NoInput,
    Outcome,
    RegisterInput,
    RenameInput,
    RescheduleInput,
    ToolInput,
    WaitlistInput,
)
from app.ai.tools.registry import Tool, ToolRegistry
from app.ai.wording import spoken
from app.calendar_sync.service import CalendarService
from app.calls.access import CallPatientAccess, IdentifyPatient
from app.clinic.models import Service
from app.conversation.state import ConversationState, SafetyDecision
from app.core.database.unit_of_work import UnitOfWork, enter_tenant_scope
from app.core.settings import Settings
from app.integrations.resolver import TenantIntegrationResolver
from app.knowledge.embeddings import MeteredEmbedder, open_embedder
from app.knowledge.schemas import KnowledgeQuery
from app.knowledge.service import KnowledgeService
from app.knowledge.storage import build_storage
from app.locations.models import Location
from app.providers.models import Provider
from app.safety import handover
from app.safety.handover_messages import handover_message
from app.tickets.service import add_callback_detail, open_ticket
from app.voice.usage import record_usage


class TicketInput(ToolInput):
    subject: str = Field(min_length=3, max_length=120, description="A few words: what is needed.")
    details: str = Field(default="", max_length=800, description="What staff need to know.")
    urgent: bool = False


class TransferInput(ToolInput):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(default="", max_length=200)
    # One of the names the server listed as people the caller can be put through to.
    target: str = Field(default="", max_length=60)


class Listing(BaseModel):
    items: list[dict[str, Any]]


def build_tools(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    resolver: TenantIntegrationResolver | None = None,
    *,
    timeout_seconds: float = 5,
) -> tuple[ToolRegistry, AppointmentFlow, ContactIdentity]:
    identity = ContactIdentity(sessions)
    flow = AppointmentFlow(
        UnitOfWork(sessions),
        CallPatientAccess(sessions),
        identity,
        # A booking asks the provider's own calendar once more first.
        CalendarService(sessions, settings),
    )

    async def locations(session: Session, state: ConversationState, _: BaseModel) -> BaseModel:
        async with sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            rows = await database.scalars(
                select(Location)
                .where(Location.tenant_id == session.tenant_id)
                .order_by(Location.name)
                .limit(20)
            )
            return Listing(
                items=[
                    {
                        "id": str(row.id),
                        "name": row.name,
                        "timezone": row.timezone,
                        "address": row.address or None,
                        "phone": row.phone or None,
                    }
                    for row in rows
                ]
            )

    async def providers(session: Session, state: ConversationState, _: BaseModel) -> BaseModel:
        async with sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            rows = await database.scalars(
                select(Provider)
                .where(Provider.tenant_id == session.tenant_id, Provider.is_active.is_(True))
                .order_by(Provider.display_name)
                .limit(20)
            )
            return Listing(
                items=[
                    {
                        "id": str(row.id),
                        "name": row.display_name,
                        "specialty": row.specialty,
                        "location_id": str(row.location_id),
                    }
                    for row in rows
                ]
            )

    async def services(session: Session, state: ConversationState, _: BaseModel) -> BaseModel:
        async with sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            rows = await database.scalars(
                select(Service)
                .where(Service.tenant_id == session.tenant_id, Service.is_active.is_(True))
                .order_by(Service.name)
                .limit(20)
            )
            return Listing(
                items=[
                    {
                        "id": str(row.id),
                        "name": row.name,
                        "description": row.description[:300] or None,
                        "minutes": row.duration_minutes,
                        **row.public_details(),
                        **(
                            {"only_doctor_ids": [str(id) for id in row.provider_ids]}
                            if row.provider_ids
                            else {}
                        ),
                    }
                    for row in rows
                ]
            )

    async def knowledge(
        session: Session, state: ConversationState, payload: BaseModel
    ) -> BaseModel:
        query = KnowledgeQuery.model_validate(payload.model_dump())
        embedder = await open_embedder(settings, resolver, session.tenant_id)
        try:
            service = KnowledgeService(UnitOfWork(sessions), build_storage(settings), embedder)
            return await service.search(session.request(state), query.question, query.limit)
        finally:
            # On a call the search is kept with the call; in a text, here.
            if isinstance(embedder, MeteredEmbedder):
                await record_usage(sessions, session.tenant_id, embedder.rows(session.tenant_id))
            await embedder.close()

    async def ticket(session: Session, state: ConversationState, payload: BaseModel) -> BaseModel:
        command = TicketInput.model_validate(payload.model_dump())
        if not session.writes:
            return Outcome(status="test_mode", say=spoken(state.language, "test_mode"))
        async with sessions.begin() as database:
            await enter_tenant_scope(database, session.request(state))
            if session.channel == "voice" and not command.urgent and handover.after_message(state):
                number = await add_callback_detail(
                    database,
                    session.tenant_id,
                    session.conversation_id,
                    f"{command.subject}\n{command.details}".strip(),
                )
                if number is not None:
                    return Outcome(status="message_taken", items=[{"ticket_number": number}])
            row = await open_ticket(
                database,
                session.tenant_id,
                source="call" if session.channel == "voice" else "sms",
                subject=command.subject,
                description=command.details,
                priority="high" if command.urgent else "normal",
                patient_id=state.identity_state.patient_id
                if state.identity_state.is_verified
                else None,
                contact=session.contact,
                call_id=session.conversation_id if session.channel == "voice" else None,
                conversation_id=None if session.channel == "voice" else session.conversation_id,
                author="assistant",
            )
            return Outcome(status="message_taken", items=[{"ticket_number": row.number}])

    async def transfer(session: Session, state: ConversationState, payload: BaseModel) -> BaseModel:
        safety = state.safety_state
        wanted = payload if isinstance(payload, TransferInput) else TransferInput()
        if session.channel == "voice":
            # Consent comes from the caller, never from a second model tool call.
            targets = handover.targets_now(session.configuration, state)
            target = handover.choose(targets, wanted.target)
            handover.offer(state, target, wanted.reason or state.last_caller_utterance)
            if target is None:
                return Outcome(
                    status="offered", say=handover_message(state.language, "offer_message")
                )
            return Outcome(
                status="offered",
                say=handover_message(state.language, "offer", target=target.name),
            )
        # By text, the team is told and gets back to the person.
        safety.decision = SafetyDecision.ESCALATE
        safety.reason, safety.source = "human_requested", "assistant"
        safety.triggered_at = datetime.now(UTC)
        return Outcome(status="handing_over")

    async def end_call(session: Session, state: ConversationState, _: BaseModel) -> BaseModel:
        if session.channel != "voice":
            return Outcome(status="not_available")
        if state.awaiting_confirmation or handover.pending(state):
            # A question to the caller is still open; it is answered first.
            return Outcome(status="not_now", next="answer_the_open_question_first")
        state.end_requested = True
        return Outcome(status="ending", next="say_a_warm_goodbye_with_a_kind_wish")

    def propose(action: Any) -> Any:
        async def handler(
            session: Session, state: ConversationState, payload: BaseModel
        ) -> BaseModel:
            return await flow.propose(session, state, action, payload)

        return handler

    tools = [
        Tool(
            "list_services",
            "Configured services, IDs and durations.",
            NoInput,
            services,
        ),
        Tool(
            "list_locations", "The clinic's locations, addresses and timezones.", NoInput, locations
        ),
        Tool(
            "list_providers",
            "Staff, specialties and locations.",
            NoInput,
            providers,
        ),
        Tool(
            "get_knowledge",
            "Search approved documents in English. Never for records or live slots.",
            KnowledgeQuery,
            knowledge,
        ),
        Tool(
            "identify_patient",
            "Redeem an 8-digit code reception gave the caller. Never guess a code.",
            IdentifyPatient,
            flow.identify,
        ),
        Tool(
            "confirm_identity",
            "Only when requested by a tool. Use the supplied name and appointment number.",
            ConfirmInput,
            flow.confirm,
        ),
        Tool(
            "register_patient",
            "Register an unknown caller under their own name and current number.",
            RegisterInput,
            flow.register,
        ),
        Tool(
            "check_availability",
            "Live slots over up to 31 days. Omit provider for alternatives.",
            AvailabilityInput,
            flow.slots,
        ),
        Tool(
            "list_my_appointments",
            "Authorized upcoming or past visits, including bookings for others.",
            AppointmentsInput,
            flow.list_appointments,
        ),
        Tool(
            "book_appointment",
            "Propose one selected available slot for server confirmation.",
            BookInput,
            propose("book_appointment"),
        ),
        Tool(
            "cancel_appointment",
            "Propose cancellation of an identified visit.",
            CancelInput,
            propose("cancel_appointment"),
        ),
        Tool(
            "reschedule_appointment",
            "Propose a verified new slot for an identified visit.",
            RescheduleInput,
            propose("reschedule_appointment"),
        ),
        Tool(
            "join_waitlist",
            "Join a waiting list for openings in the requested interval.",
            WaitlistInput,
            flow.join_waitlist,
        ),
        Tool(
            "wait_status",
            "Queue position and estimated delay today.",
            NoInput,
            flow.wait_status,
        ),
        Tool(
            "change_patient_name",
            "Correct a name on a booking without moving it.",
            RenameInput,
            flow.rename,
        ),
        Tool(
            "create_ticket",
            "Leave a staff message. Report success only after message_taken.",
            TicketInput,
            ticket,
        ),
        Tool(
            "transfer_to_staff",
            "Request staff help or a named target. Server checks consent.",
            TransferInput,
            transfer,
        ),
        Tool(
            "end_call",
            "End after goodbye with no open request.",
            NoInput,
            end_call,
        ),
    ]
    return ToolRegistry(tools, timeout_seconds), flow, identity
