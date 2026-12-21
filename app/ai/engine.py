"""One turn of the receptionist, the same on the phone, by text and in the test chat.

The engine yields what happens as it happens: sentences as soon as they are complete,
lookups as they start and finish, a hand-over when a person is needed, and at the end
what the turn cost. The channel decides what to do with each: speak it, send it, show it.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.ai.catalog import ALL_TOOLS, MUTATION_TOOLS
from app.ai.consent import ConsentReader
from app.ai.identity import ContactIdentity
from app.ai.llm.base import (
    ChatRequest,
    Completed,
    LLMBlockedError,
    LLMInterruptedError,
    LLMInvalidResponseError,
    LLMProvider,
    LLMProviderError,
    ModelEvent,
    TextDelta,
    ToolCall,
    ToolResult,
    Turn,
    Usage,
    UsageMeter,
    UserTurn,
)
from app.ai.memory import CallerHistory, pending_summary, records_trusted, refresh_summary
from app.ai.prompts import history, language_name, prompt_parts
from app.ai.sentences import SentenceSplitter
from app.ai.session import AssistantAuthorizationError, Session
from app.ai.tools.appointments import AppointmentFlow, conflicting_periods
from app.ai.tools.registry import ToolRegistry, ToolValidationError
from app.ai.wording import spoken
from app.conversation.confirmation import confirmation_answer, plain_answer
from app.conversation.language import CHECK_WORDS, reply_fits
from app.conversation.manager import ConversationStateManager
from app.conversation.promises import claims_a_booking, promises_a_lookup, settles_a_time
from app.conversation.redaction import redact_verification_secrets
from app.conversation.state import ConversationState, SafetyDecision
from app.core.errors import ApplicationError
from app.knowledge.digest import ClinicKnowledge
from app.safety import handover
from app.safety.engine import SafetyEngine
from app.safety.handover_messages import handover_message
from app.safety.numbers import emergency_lines
from app.safety.rules import deterministic_rule

logger = logging.getLogger(__name__)

# Their results concern who the person is; they are not repeated in later turns.
UNREMEMBERED_TOOLS = frozenset(
    {"identify_patient", "confirm_identity", "register_patient", "check_availability"}
)
REUSE_WITHIN_TURN = frozenset(
    {
        "check_availability",
        "create_ticket",
        "join_waitlist",
        "change_patient_name",
        "get_knowledge",
        "list_services",
        "list_locations",
        "list_providers",
    }
)
MAX_STEPS = 4
MAX_TOOL_CALLS = 6
TURN_SECONDS = 25.0
# The quick document lookup before a reply never holds it up for longer than this.
LOOKUP_SECONDS = 0.25
KnowledgeLookup = Callable[[UUID, str], Awaitable[list[dict[str, str]]]]

# How long the first words wait for the model's safety reading of what was said. None:
# the reply starts at once, and an alarm raised later cuts in (see `Say.urgent`).
SAFETY_WAIT_SECONDS = 0.0
# Not the caller: the server reminding the model of a lookup it said it would make.
KEEP_PROMISE = (
    "(Server note, not the caller.) You told the caller you would check. Make that "
    "lookup now with a tool, without saying anything first."
)

# Not the caller: the server asking for a reply in the call's language.
# What it was going to say goes with it: asked again without it, the model started
# over and asked for a name it had just been given (23 Nov call b91e9a3f).
RIGHT_LANGUAGE = (
    "(Server note, not the caller.) That reply was not in {language}, the language of "
    'this call, so none of it was said: "{draft}". Say the same thing in {language} '
    "only, carrying on from where the conversation is, with what they just told you: "
    "they have been greeted already, so do not greet them again."
)
# The most of an unsaid reply quoted back.
DRAFT_CHARS = 400
# A sentence that only says hello (and perhaps welcomes them to the clinic), in any of
# the call languages. After a language switch the model sometimes started over with
# one ("नमस्ते! ...", 17 Nov call): once the person has been greeted it is not said.
_GREETING = re.compile(
    r"^\W*(hello|hi|hey|good (morning|afternoon|evening)|namaste|namaskar|kem cho|"
    # Not followed by more of a word; \b fails after a Hindi or Gujarati vowel sign.
    r"नमस्ते|नमस्कार|प्रणाम|નમસ્તે|નમસ્કાર|કેમ છો)(?![\wऀ-ൿ])",
    re.IGNORECASE,
)
_WELCOME = re.compile(r"welcome|swagat|स्वागत|સ્વાગત", re.IGNORECASE)


def without_greeting(state: ConversationState, said: list[str], line: str) -> str:
    """The line as it should be said once the person has been greeted: nothing when it
    only greets, and without its "Hi Nimit," when a question follows (heard after a
    caller's "Ha." on 23 Nov). Any other line, as it is."""
    if greets_again(state, said, line):
        return ""
    if said or not state.last_agent_response:
        return line
    opening = _GREETING.match(line)
    if opening is None:
        return line
    rest = line[opening.end() :]
    # The name or honorific after the greeting, up to its first pause.
    pause = re.match(r"^[^,!.।?]{0,30}?[,!.।]\s*", rest)
    rest = rest[pause.end() :] if pause else rest.lstrip(" ,!.।")
    if not rest.strip():
        return ""
    return rest[0].upper() + rest[1:]


def greets_again(state: ConversationState, said: list[str], line: str) -> bool:
    """A reply's first sentence that only greets, when the person has been greeted.
    Short: a longer sentence that starts with "hi" says more, and is kept."""
    if said or not state.last_agent_response:
        return False
    words = line.split()
    if len(words) > 8 or "?" in line:
        return False
    return bool(_GREETING.search(line)) or (len(words) <= 6 and bool(_WELCOME.search(line)))


# Not the caller: the server, when a reply spoke of an offered time as settled.
BOOK_IT = (
    "(Server note, not the caller.) You spoke of {time} as settled, but nothing is booked "
    "until book_appointment and their yes. If they chose it, call book_appointment now "
    "(register_patient first if person_is_known is false) without saying anything first. "
    "If they did not choose it, say nothing."
)

# Not the caller: the server, when a reply said something is booked and nothing is.
NOT_BOOKED = (
    "(Server note, not the caller.) You said it is booked, or that you are booking it, "
    "but nothing is booked: only book_appointment and their yes to the server's question "
    "book anything. If they chose a time, call book_appointment now with exactly that "
    "time, without saying anything first. Otherwise tell them in one short sentence that "
    "it is not booked yet, and ask which time they want."
)

Outcome = Literal[
    "answered", "confirmation", "safety", "handoff", "unavailable", "blocked", "interrupted"
]


# A plain "no, thanks" is answered with a fixed line; anything longer is a new request.
PLAIN_NO_WORDS = 4


def _says_more_than_no(words: str) -> bool:
    return "?" in words or len(words.split()) > PLAIN_NO_WORDS


class LanguageGate:
    """Holds the first words of a reply until there are enough to tell their language.

    A reply in another language than the call's is then not said at all (27 Oct: an
    English line in a Hindi call); `wrong` is set and the model is asked again.
    """

    def __init__(self, language: str, *, check: bool) -> None:
        self._language = language
        self._checking = check
        self._strict = check
        self._held: list[str] = []
        self.wrong = False

    def feed(self, sentence: str) -> list[str]:
        """What can be said now."""
        if self.wrong:
            return []
        if not self._checking:
            # Once the reply has begun, a later sentence in another language is left out.
            fits = not self._strict or reply_fits(sentence, self._language)
            return [sentence] if fits else []
        self._held.append(sentence)
        if len(" ".join(self._held).split()) < CHECK_WORDS:
            return []
        return self._decide()

    def finish(self, rest: str) -> list[str]:
        """The end of the reply: whatever is still held, checked if it was not yet."""
        if rest:
            self._held.append(rest)
        if self.wrong or not self._checking:
            return self._held if not self.wrong else []
        return self._decide()

    def _decide(self) -> list[str]:
        self._checking = False
        if not reply_fits(" ".join(self._held), self._language):
            self.wrong = True
            return []
        ready, self._held = self._held, []
        return ready


# Narrow, whole-utterance matches only. Complex requests still need the conversation engine.
_CONTACT = re.compile(
    r"(?:(?:what(?:'s| is)|tell me|give me|can i have) )?(?:the |your )?"
    r"(?:(?:clinic|business|salon|spa|office)(?:'s)? )?"
    r"(?P<field>address|phone number|email(?: address)?|website|location)"
    r"(?: please)?"
)
_ADDRESS = re.compile(
    r"where are you(?: located)?|where is (?:your|the) (?:clinic|salon|spa|office)|"
    r"(?:aapka |(?:clinic|salon) ka )?(?:address|pata) (?:kya hai|bataiye)|"
    r"(?:आपका |क्लिनिक का )?(?:पता|एड्रेस) क्या है|(?:ક્લિનિકનું |તમારું )?સરનામું શું છે|"
    r"¿?cuál es (?:su|la) dirección|quelle est votre adresse|wie lautet ihre adresse|"
    r"qual é o (?:seu )?endereço"
)


def public_contact(session: Session, words: str) -> str | None:
    text = " ".join(words.casefold().split()).rstrip(" ?.।!")
    match = _CONTACT.fullmatch(text)
    if not match and not _ADDRESS.fullmatch(text):
        return None
    field = match["field"] if match else "address"
    clinic = session.configuration.clinic
    if field in {"address", "location"}:
        if (session.directory or {}).get("locations"):
            return None
        value = clinic.address
    elif field == "phone number":
        value = clinic.phone
    elif field.startswith("email"):
        value = clinic.email
    else:
        value = clinic.website
    return value.strip() or None


def _reminder(state: ConversationState, completed: Completed) -> str | None:
    """A server note for the model when its reply left something undone, or None."""
    text = completed.turn.text
    if completed.turn.tool_calls:
        return None
    # "Let me check" and nothing more would leave the caller in silence. A question
    # back ("...may I have your name?") waits for the caller.
    if promises_a_lookup(text) and not text.rstrip().endswith("?"):
        return KEEP_PROMISE
    # A time spoken of as theirs, but nothing is booked until book_appointment and
    # their yes (27 Oct: "पक्का, सवा नौ बजे का रख लेते हैं" and no booking).
    if state.appointment_operation is None:
        settled = settles_a_time(text, state.active_flow_state.offered_slots)
        if settled is not None:
            return BOOK_IT.format(time=settled)
    # 17 Nov: "मैं अभी बुक कर देती हूँ", then "बुक कर दिया है" for a time never offered,
    # and nothing was booked.
    # Only while times are on offer: an appointment they already have may be spoken of.
    operation = state.appointment_operation
    if (
        claims_a_booking(text)
        and state.active_flow_state.offered_slots
        and not state.listed_own_appointments
        and (operation is None or operation.action != "book_appointment")
    ):
        return NOT_BOOKED
    return None


async def _close(stream: AsyncIterator[Any]) -> None:
    """Stop a model reply that is not wanted, so its request ends too."""
    close = getattr(stream, "aclose", None)
    if close is not None:
        await close()


@dataclass(frozen=True)
class Say:
    """The next piece of the reply, complete enough to speak or send."""

    text: str
    # Stop whatever is still being said and say this instead (a safety alarm).
    urgent: bool = False


@dataclass(frozen=True)
class Working:
    tool: str
    # What the lookup is for (the doctor, the day), so the call can say so aloud.
    arguments: dict[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class Worked:
    tool: str
    ok: bool


@dataclass(frozen=True)
class Handoff:
    """A person has to take it from here."""

    reason: Literal["requested", "emergency", "unavailable"]


@dataclass(frozen=True)
class Done:
    outcome: Outcome
    reply: str
    tools: tuple[str, ...] = ()
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    first_text_ms: int | None = None
    total_ms: int = 0
    steps: int = 0
    error: str | None = None
    # What the quick checks beside this reply used (safety, yes/no, summary).
    checks: Usage = field(default_factory=Usage)
    # Where the reply was served, when the provider says.
    served_by: str = ""
    # Whose model account paid for the reply: "platform", or "clinic" for its own.
    paid_by: str = "platform"


Event = Say | Working | Worked | Handoff | Done


class Model(Protocol):
    def stream(self, request: ChatRequest) -> AsyncIterator[ModelEvent]: ...


class Engine:
    def __init__(
        self,
        model: Model,
        registry: ToolRegistry,
        flow: AppointmentFlow,
        safety: SafetyEngine,
        identity: ContactIdentity,
        history: CallerHistory | None = None,
        consent: ConsentReader | None = None,
        *,
        meter: UsageMeter | None = None,
        lookup: KnowledgeLookup | None = None,
        text_summarizer: LLMProvider | None = None,
    ) -> None:
        self.model = model
        # Clinic documents sharing the person's words, read before each reply when the
        # clinic's documents are too long for the instructions.
        self.lookup = lookup
        self.text_summarizer = text_summarizer
        self.registry = registry
        self.flow = flow
        self.safety = safety
        self.identity = identity
        # Earlier calls and coming appointments, for a caller whose identity is trusted.
        self.history = history
        # Reads a yes/no the rules could not, while a question to the caller is open.
        self.consent = consent
        # Collects what the quick checks used, to be kept with the reply.
        self.meter = meter

    async def run(
        self, session: Session, state: ConversationState, utterance: str
    ) -> AsyncIterator[Event]:
        """Reply to what the person just said. The channel has already put their words
        into the state's transcript."""
        started = perf_counter()
        said: list[str] = []
        tools: list[str] = []
        usage, model, steps, served_by = Usage(), "", 0, ""
        first_text_ms: int | None = None
        semantic: asyncio.Task[str | None] | None = None

        def say(text: str, *, urgent: bool = False) -> Say:
            nonlocal first_text_ms
            if first_text_ms is None:
                first_text_ms = int((perf_counter() - started) * 1000)
            said.append(text)
            return Say(text, urgent)

        def done(outcome: Outcome, error: str | None = None) -> Done:
            return Done(
                outcome,
                " ".join(said),
                tuple(tools),
                usage,
                model,
                first_text_ms,
                int((perf_counter() - started) * 1000),
                steps,
                error,
                self.meter.take() if self.meter is not None else Usage(),
                served_by,
                self.meter.paid_by if self.meter is not None else "platform",
            )

        def handoff() -> Handoff | None:
            decision = state.safety_state.decision
            if decision == SafetyDecision.EMERGENCY_PROTOCOL:
                return Handoff("emergency")
            if decision in {SafetyDecision.TRANSFER, SafetyDecision.ESCALATE}:
                return Handoff("requested")
            return None

        async def direct_reply() -> AsyncIterator[Event]:
            session.validate_binding(state)
            if not utterance.strip() or len(utterance) > 4000:
                raise ToolValidationError("Invalid utterance size")
            transfer = self._transfer_answer(session, state, words)
            if transfer is True:
                line = self._handoff_line(state)
                yield Handoff("requested")
                yield say(line)
                yield done("handoff")
                return
            if transfer is False:
                yield say(handover_message(state.language, "declined"))
                yield done("answered")
                return
            # 1. The instant safety rules. They need no model and nothing outranks them.
            clock = None
            if (
                state.active_flow_state.offered_slots
                and "check_availability" in session.available_tools
                and not state.awaiting_confirmation
                and not state.identity_state.pending_name
                and not handover.pending(state)
            ):
                clock = conflicting_periods(words, state.language)
            # A clarification has no model stream to run the safety check alongside.
            fixed = await self.safety.evaluate(state, words, semantic=clock is not None)
            if fixed is not None:
                if (event := handoff()) is not None:
                    yield event
                yield say(fixed)
                if self._offer_after_emergency(state):
                    yield say(handover_message(state.language, "after_emergency"))
                yield done("safety")
                return
            session.validate(state)
            if clock:
                state.failed_replies = 0
                yield say(clock)
                yield done("answered")
                return
            # 2. Who they are, and what is known about them.
            await self._know_the_caller(session, state)
            # 3. What the server answers itself: a code, or yes/no to its own question.
            answer = await self._answer(state, words)
            direct = await self.flow.before_turn(session, state, utterance, answer)
            if direct is not None:
                state.failed_replies = 0
                tools.append(direct.tool)
                yield say(direct.response)
                if direct.needs_staff:
                    yield Handoff("unavailable")
                    yield done("handoff")
                    return
                yield done("confirmation")
                return
            if contact := public_contact(session, words):
                state.failed_replies = 0
                handover.withdraw(state)
                yield say(contact)
                yield done("answered")
                return

        words = redact_verification_secrets(utterance)
        try:
            async for event in direct_reply():
                yield event
                if isinstance(event, Done):
                    return
            # 4. The model, with its own reading of the risk running beside it.
            if self.safety.classifier is not None:
                semantic = asyncio.create_task(self.safety.semantic_check(state, words))
            if (
                session.channel == "sms"
                and self.text_summarizer
                and (pending := pending_summary(state))
            ):
                # Finish inside the message lease, before persistence and meter collection.
                await refresh_summary(self.text_summarizer, state, *pending, 2.0)
            turns: list[Turn] = history(state, words)
            specs = self.registry.specs(session)
            system, context = prompt_parts(session, state, await self._documents(session, words))
            # The notes go in front of their latest words, wherever later steps add turns.
            latest = len(turns) - 1
            conversation = str(session.conversation_id)
            reminded = False
            relanguaged = False
            executed: list[tuple[ToolCall, dict[str, Any]]] = []

            listed: list[dict[str, Any]] = []

            def deliver(line: str) -> str:
                line = without_greeting(state, said, line)
                # A corrective tool round is too late once a false success has been spoken.
                # A prior lookup or write never authorizes a new success claim.
                # Actual writes and their confirmation lines bypass model delivery.
                if claims_a_booking(line):
                    # Restate only verified details of a visit just retrieved. Never
                    # repeat a model-supplied beneficiary or claim a second write.
                    matches = [
                        row
                        for row in listed
                        if row.get("when") and row["when"].casefold() in line.casefold()
                    ]
                    if len(matches) == 1:
                        return ", ".join(
                            str(matches[0][key])
                            for key in ("for", "doctor", "when")
                            if matches[0].get(key)
                        )
                    return ""
                if settles_a_time(line, state.active_flow_state.offered_slots):
                    return ""
                return line

            def lookup_reply(call: ToolCall, result: dict[str, Any]) -> str:
                if (
                    call.name == "check_availability"
                    and result.get("status") == "no_availability"
                    and session.channel == "voice"
                ):
                    waitlist = any(spec.name == "join_waitlist" for spec in specs)
                    key = "no_openings_waitlist" if waitlist else "no_openings"
                    return spoken(state.language, key)
                if (
                    call.name == "get_knowledge"
                    and result.get("status") == "not_found"
                    and not said
                ):
                    configured = session.configuration
                    return configured.receptionist.unknown_answer_in(
                        state.language, configured.clinic.name
                    )
                return str(result.get("offer") or "")

            while steps < MAX_STEPS:
                if perf_counter() - started > TURN_SECONDS:
                    raise TimeoutError
                steps += 1
                # On a call the first words are spoken while the rest is written.
                splitter = SentenceSplitter(first_clause=session.channel == "voice")
                gate = LanguageGate(state.language, check=not relanguaged)
                completed: Completed | None = None
                drafted: list[str] = []
                stream = self.model.stream(
                    ChatRequest(system, tuple(turns), specs, context, conversation, latest)
                )
                try:
                    async for item in stream:
                        if not isinstance(item, TextDelta):
                            completed = item
                            continue
                        drafted.append(item.text)
                        for sentence in splitter.feed(item.text):
                            semantic, alarm = await self._alarm(semantic, started)
                            if alarm is not None:
                                if (event := handoff()) is not None:
                                    yield event
                                yield say(alarm, urgent=bool(said))
                                yield done("safety")
                                return
                            for line in gate.feed(sentence):
                                line = deliver(line)
                                if line:
                                    yield say(line)
                        if gate.wrong:
                            break
                except LLMInvalidResponseError:
                    if not reminded or not said:
                        raise
                    # Reminded of a lookup, it had nothing to look up: what it
                    # already said stands.
                    yield done("answered")
                    return
                if gate.wrong:
                    await _close(stream)
                if completed is None and not gate.wrong:
                    raise LLMInvalidResponseError("LLM returned no usable response")
                if completed is not None:
                    state.failed_replies = 0
                    usage = usage + completed.usage
                    model = completed.model or model
                    served_by = completed.served_by or served_by
                    semantic, alarm = await self._alarm(semantic, started)
                    if alarm is not None:
                        if (event := handoff()) is not None:
                            yield event
                        yield say(alarm, urgent=bool(said))
                        yield done("safety")
                        return
                    ready = gate.finish(splitter.finish(cut_off=completed.finish == "length"))
                    for line in ready:
                        line = deliver(line)
                        if line:
                            yield say(line)
                if gate.wrong or completed is None:
                    # Nothing of it was said; asked for again in the call's language, once.
                    relanguaged = True
                    draft = " ".join("".join(drafted).split())[:DRAFT_CHARS]
                    note = RIGHT_LANGUAGE.format(
                        language=language_name(state.language), draft=draft.replace('"', "'")
                    )
                    turns.append(UserTurn(note))
                    continue
                calls = completed.turn.tool_calls
                note = None if reminded or steps >= MAX_STEPS else _reminder(state, completed)
                if note is not None:
                    reminded = True
                    turns += [completed.turn, UserTurn(note)]
                    continue
                if not calls:
                    if not said:
                        raise LLMInvalidResponseError("No deliverable reply")
                    yield done("answered")
                    return
                if len(tools) + len(calls) > MAX_TOOL_CALLS:
                    raise ToolValidationError("Tool budget exhausted")
                turns.append(completed.turn)
                proposals = [call for call in calls if call.name in MUTATION_TOOLS]
                # Lookups and registering first, the proposal last: its question to the
                # person ends the turn, and it needs to know who they are ("my name is
                # Asha" comes as register_patient and book_appointment together).
                ordered = [call for call in calls if call.name not in MUTATION_TOOLS] + proposals
                for call in ordered:
                    duplicate = next(
                        (
                            output
                            for previous, output in executed
                            if previous.name == call.name and previous.arguments == call.arguments
                        ),
                        None,
                    )
                    if duplicate is not None:
                        if call.name == "check_availability" and len(calls) == 1:
                            yield say(spoken(state.language, "clarify_search"))
                            yield done("answered")
                            return
                        turns.append(ToolResult(call.id, call.name, duplicate))
                        continue
                    yield Working(call.name, call.arguments or {})
                    result, ok = await self._execute(session, state, call, len(proposals))
                    tools.append(call.name)
                    if call.name == "list_my_appointments":
                        visits: list[dict[str, Any]] = result.get("items") or []
                        listed = [row for row in visits if ok and row.get("status") == "booked"]
                    invalid_search = (
                        call.name == "check_availability"
                        and result.get("status") == "invalid_arguments"
                    )
                    if (ok and call.name in REUSE_WITHIN_TURN) or invalid_search:
                        executed.append((call, result))
                    ConversationStateManager.record_tool_call(state, call.name)
                    if call.name not in UNREMEMBERED_TOOLS:
                        state.record_lookup(call.name, result)
                    yield Worked(call.name, ok)
                    turns.append(ToolResult(call.id, call.name, result))
                    if (event := handoff()) is not None:
                        # The tool asked for a person.
                        line = self._handoff_line(state)
                        yield event
                        yield say(line)
                        yield done("handoff")
                        return
                    spoken_by_server = str(result.get("say") or "")
                    if spoken_by_server:
                        # The server's own wording, such as the question to confirm.
                        yield say(spoken_by_server)
                        yield done("confirmation")
                        return
                    if len(calls) == 1 and (offered := lookup_reply(call, result)):
                        yield say(offered)
                        yield done("answered")
                        return
            if (
                tools
                and set(tools) == {"check_availability"}
                and len(executed) == len(tools)
                and not said
            ):
                yield say(spoken(state.language, "clarify_search"))
                yield done("answered")
                return
            raise ToolValidationError("Step budget exhausted")
        except AssistantAuthorizationError:
            yield say(spoken(state.language, "unavailable"))
            yield done("blocked", "not_authorized")
        except (LLMBlockedError, LLMInvalidResponseError) as error:
            # Nothing usable came back. Say so and offer a person; do not guess.
            if self.safety.ask_first:
                yield say(self._offer_help(state, "could_not_answer"))
            else:
                yield say(spoken(state.language, "could_not_answer"))
            yield done("blocked", error.code)
        except LLMInterruptedError as error:
            # Part of the reply was already delivered; it is never said twice.
            yield say(spoken(state.language, "say_again"))
            yield done("interrupted", error.code)
        except (LLMProviderError, TimeoutError, ToolValidationError, ValidationError) as error:
            code = error.code if isinstance(error, LLMProviderError) else "could_not_finish"
            logger.warning(
                "assistant_turn_unavailable",
                extra={
                    "call_id": str(session.conversation_id) if session.channel == "voice" else None,
                    "error_type": code,
                    "reason": type(error).__name__,
                },
            )
            state.failed_replies += 1
            if self.safety.ask_first:
                if state.failed_replies == 1 and not state.safety_state.transfer_attempted:
                    # On a call, the caller decides: put through, or a message for the team.
                    yield say(self._offer_help(state, "trouble"))
                    yield done("unavailable", code)
                    return
                # Still failing: asking again would only go round in circles (calls
                # 88400cf3, d52fb2b0). The team gets the request, the call ends kindly.
                handover.withdraw(state)
                yield Handoff("unavailable")
                yield say(spoken(state.language, "staff_will_call"))
                yield say(self._farewell(session, state))
                state.end_requested = True
                yield done("unavailable", code)
                return
            yield say(
                spoken(
                    state.language,
                    "staff_will_call" if session.channel == "voice" else "staff_will_reply",
                )
            )
            yield Handoff("unavailable")
            yield done("unavailable", code)
        finally:
            if semantic is not None and not semantic.done():
                semantic.cancel()

    def _transfer_answer(
        self, session: Session, state: ConversationState, words: str
    ) -> bool | None:
        clinic = session.configuration.clinic
        self.safety.lines = emergency_lines(clinic.phone, clinic.timezone)
        if not self.safety.ask_first:
            return None
        self.safety.transfer_available = bool(handover.targets_now(session.configuration, state))
        if not handover.pending(state):
            handover.withdraw(state)
            return None
        rule = deterministic_rule(words, state.safety_state.context_hint)
        if rule.decision == SafetyDecision.EMERGENCY_PROTOCOL:
            handover.withdraw(state)
            return None
        agreed = handover.consent(words, confirmation_answer(words))
        if agreed is True:
            handover.agree(state, can_transfer=self.safety.transfer_available)
            return True
        if agreed is False:
            handover.withdraw(state)
            if not _says_more_than_no(words):
                return False
        return None

    async def _documents(self, session: Session, words: str) -> list[dict[str, str]]:
        knowledge = session.knowledge
        if self.lookup is None or not isinstance(knowledge, ClinicKnowledge):
            return []
        if not knowledge.searched or plain_answer(words):
            return []
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                return await self.lookup(session.tenant_id, words)
        except TimeoutError:
            logger.warning("knowledge_lookup_slow")
            return []

    async def _know_the_caller(self, session: Session, state: ConversationState) -> None:
        """A number that belongs to one patient identifies them; then their name and,
        when their records may be used, what is known from earlier calls."""
        if not state.identity_state.is_verified and session.contact and session.writes:
            try:
                await self.identity.recognise(session, state)
            except ApplicationError:
                logger.warning("assistant_recognition_failed")
        if self.history is None:
            return
        if state.caller_name is None and state.identity_state.is_verified:
            try:
                state.caller_name = await self.history.name(session, state) or ""
            except (ApplicationError, SQLAlchemyError):
                logger.warning("assistant_name_unavailable")
                state.caller_name = ""
        if state.caller_history is None and records_trusted(session, state):
            try:
                state.caller_history = await self.history.load(session, state)
            except (ApplicationError, SQLAlchemyError):
                logger.warning("assistant_history_unavailable")
                state.caller_history = ""

    async def _execute(
        self, session: Session, state: ConversationState, call: ToolCall, proposals: int
    ) -> tuple[dict[str, Any], bool]:
        """One tool call's result for the model, and whether it worked. A failure is told
        to the model, which can try again; only a refusal to act ends the turn."""
        try:
            if call.name in MUTATION_TOOLS and proposals > 1:
                raise ToolValidationError("Propose one change at a time")
            result, ok = await self.registry.execute(session, state, call), True
        except AssistantAuthorizationError:
            raise
        except (ToolValidationError, ValidationError, ValueError):
            # The model can read this and try again with better arguments.
            result, ok = {"status": "invalid_arguments"}, False
        except (TimeoutError, ApplicationError) as error:
            code = error.code if isinstance(error, ApplicationError) else "timeout"
            result, ok = {"status": "failed", "reason": code}, False
        logger.info(
            "assistant_tool",
            extra={
                "call_id": str(session.conversation_id) if session.channel == "voice" else None,
                "reason": call.name if call.name in ALL_TOOLS else "unknown_tool",
                "outcome": str(result.get("status", "")),
            },
        )
        return result, ok

    async def _answer(self, state: ConversationState, words: str) -> bool | None:
        """The reply read as yes or no, when the caller was asked something."""
        operation = state.appointment_operation
        booking = operation is not None and operation.status == "proposed"
        naming = state.identity_state.pending_name is not None
        if not booking and not naming and not (self.safety.ask_first and handover.pending(state)):
            return None
        answer = confirmation_answer(words, state.language)
        source = "rules"
        if answer is None and self.consent is not None and not any(c.isdigit() for c in words):
            answer = await self.consent.read(state.last_agent_response or "", words)
            source = "model"
        logger.info(
            "assistant_answer_read",
            extra={
                "source": source,
                "answer": {True: "yes", False: "no", None: "unclear"}[answer],
                "about": "booking" if booking else "name" if naming else "transfer",
            },
        )
        return answer

    def _handoff_line(self, state: ConversationState) -> str:
        if not self.safety.ask_first:
            return self.safety.message(state)
        decision = state.safety_state.decision
        key = "connecting" if decision == SafetyDecision.TRANSFER else "message_taken"
        return handover_message(state.language, key)

    @staticmethod
    def _farewell(session: Session, state: ConversationState) -> str:
        name = state.caller_name
        return spoken(
            state.language,
            "farewell_name" if name else "farewell",
            clinic=session.configuration.clinic.name,
            name=name or "",
        )

    def _offer_help(self, state: ConversationState, reason: str) -> str:
        """Something went wrong on this side: offer a person, or a message for the team."""
        handover.offer(state, None, state.last_caller_utterance)
        available = self.safety.transfer_available
        if reason == "could_not_answer" and not available:
            return spoken(state.language, "could_not_answer")
        return handover_message(state.language, "trouble_offer" if available else "trouble_message")

    def _offer_after_emergency(self, state: ConversationState) -> bool:
        """After the emergency script, once, the caller may also be put through."""
        safety = state.safety_state
        if not (
            self.safety.ask_first
            and self.safety.transfer_available
            and safety.decision == SafetyDecision.EMERGENCY_PROTOCOL
            and not safety.event_recorded
            and not safety.transfer_offered
        ):
            return False
        handover.offer(state, None, "Possible emergency")
        return True

    @staticmethod
    async def _alarm(
        task: asyncio.Task[str | None] | None, started: float
    ) -> tuple[asyncio.Task[str | None] | None, str | None]:
        """The safety reply if the model's reading raised the alarm.

        The first words wait a moment for it; after that it is checked without waiting.
        """
        if task is None:
            return None, None
        if not task.done():
            remaining = SAFETY_WAIT_SECONDS - (perf_counter() - started)
            if remaining > 0:
                await asyncio.wait({task}, timeout=remaining)
        if not task.done():
            return task, None
        try:
            return None, task.result()
        except Exception:
            # The rules already ran; a failed second opinion changes nothing.
            return None, None
