"""What happens after the caller finishes speaking: the reply, spoken sentence by
sentence while the rest is still being written, and whatever has to follow it."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import replace
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.engine import Done, Engine, Event, Handoff, Say, Working
from app.ai.llm.base import LLMProvider
from app.ai.memory import pending_summary, refresh_summary
from app.ai.session import Session
from app.ai.usage import record_turn
from app.ai.wording import filler, holding, spoken
from app.audit.events import AuditAction
from app.calls.service import CallService
from app.conversation.backchannel import is_closing, is_line_check, says_farewell, wants_to_end
from app.conversation.manager import ConversationStateManager
from app.conversation.mood import fresh
from app.conversation.promises import announces_lookup
from app.conversation.state import ConversationState, Mood, SafetyDecision
from app.conversation.store import ConversationStateStore
from app.core.database.rls import set_tenant_scope
from app.core.errors import ApplicationError
from app.core.settings import Settings
from app.languages import as_speaker, family, name_in
from app.languages import language as registry_language
from app.safety import handover
from app.safety.messages import transfer_failed_message
from app.safety.transfer import TransferError, hang_up, transfer_call
from app.tickets.service import open_ticket
from app.voice.acknowledge import (
    acknowledgement,
    after_acknowledgement,
    comforting,
)
from app.voice.metrics import VoiceMetrics
from app.voice.narration import narration
from app.voice.pipeline import Speech, VoicePipeline
from app.voice.stt.base import TranscriptionResult
from app.voice.telephony import CallProvider
from app.voice.tts.base import TTSError
from app.voice.tts.delivery import CLEAR, GENTLE, NEUTRAL, WARM, Delivery, for_mood

logger = logging.getLogger(__name__)

# A person answers within a beat: when nothing is ready this soon after the caller
# stopped, a short "Okay," is said while the answer is worked out (app.voice.acknowledge).
ACK_AFTER_SECONDS = 0.2
# A wait longer than this gets a second, softer line. A lookup is narrated as it starts
# instead (see app.voice.narration).
FILLER_AFTER_SECONDS = 3.0
# A lookup still going on after the first line: a short "nearly there" this long after
# the last thing said, and again after as long, a few times at most. On 17 Nov a
# reply took seven seconds after one line, and the caller heard nothing.
HOLD_AFTER_SECONDS = 3.5
MAX_HOLDS = 3
# Recognition this unsure of a few words is asked for again, not answered. A longer
# sentence goes to the model, which can ask about just the part that was unclear.
UNCLEAR_BELOW = 0.5
UNCLEAR_MAX_WORDS = 3
# Turns out of the model's view are summarized in batches of this many.
SUMMARY_SECONDS = 8.0
TICKETS = {
    "requested": "Caller asked to speak to someone",
    "emergency": "Possible emergency on a call",
    "unavailable": "The receptionist could not finish a call",
}


class CallReceptionist:
    def __init__(
        self,
        *,
        engine: Engine,
        session: Session,
        state: ConversationState,
        store: ConversationStateStore,
        store_ttl_seconds: int,
        service: CallService,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        account: CallProvider,
        metrics: VoiceMetrics,
        summarizer: LLMProvider | None = None,
    ) -> None:
        self.engine = engine
        self.session = session
        self.state = state
        self.store = store
        self.store_ttl_seconds = store_ttl_seconds
        self.service = service
        self.sessions = sessions
        self.settings = settings
        self.account = account
        self.metrics = metrics
        self.pipeline: VoicePipeline | None = None
        # Set once the call has been put through to a person.
        self.transferred = False
        self._fillers = 0
        self._holds = 0
        # The last waiting line said; the next one is another, so none comes twice running.
        self._last_wait: str | None = None
        # Lookup narrations and fillers already said on this call; none is said twice.
        self._said_lines: set[str] = set()
        # What a noise interrupted, said once the caller turns out to have said nothing.
        self._unsaid: list[str] = []
        # The last turn was too unclear to answer and the caller was asked to repeat it.
        self._asked_again = False
        # The quicker model: the running summary of a long call.
        self.summarizer = summarizer
        self._summarizing: asyncio.Task[None] | None = None
        # The receptionist ended the call after saying goodbye.
        self.ended = False
        # Tickets opened during the call, so an after-hours call is not ticketed twice.
        self.tickets = 0
        # When the caller's last words ended, for the time until the reply was heard.
        self._turn_started: float | None = None
        # Acknowledgements said so far, so the next one is a different word.
        self._acks = 0
        self._last_ack: str | None = None
        # The mood last counted, so a mood that lasts several turns is counted once.
        self._counted_mood = Mood.NEUTRAL
        self._caller_closing = False

    async def reply(self, result: TranscriptionResult) -> None:
        if self.pipeline is None or not result.is_final or not result.text.strip():
            return
        if self._unsaid and is_line_check(result.text):
            # "Hello?" after a reply was cut off or never played: say it again.
            await self.resume()
            return
        self._unsaid = []
        self._turn_started = monotonic()
        # Thanks, okay, bye: a goodbye in answer to this ends the call once it is heard.
        self._caller_closing = is_closing(result.text, self.state.language)
        if self.state.end_requested or self.state.said_farewell:
            if is_closing(result.text, self.state.language):
                # "Bye", "thank you", "you can cut it" after the goodbye: end the call.
                await self._end_call("goodbye")
                return
            # They are not done after all.
            self.state.end_requested = self.state.said_farewell = False
        if self._saying_goodbye(result.text):
            await self._goodbye()
            return
        if (
            result.confidence < UNCLEAR_BELOW
            and len(result.text.split()) <= UNCLEAR_MAX_WORDS
            and (not self._asked_again or self.state.awaiting_confirmation)
        ):
            # Probably misheard: ask once rather than answer the wrong thing. A second
            # unclear answer goes to the model, which can still ask in its own words.
            self._asked_again = True
            if (
                self.state.appointment_operation
                and self.state.appointment_operation.status == "proposed"
            ):
                self.state.confirmation_state.reset()
                self.state.appointment_operation = None
            await self._respond(self._lines(spoken(self.state.language, "line_unclear")))
            return
        self._asked_again = False
        await self._tell_unavailable_language()
        ack = self._acknowledgement(result.text)
        await self._respond(self.engine.run(self.session, self.state, result.text), acknowledge=ack)

    def _acknowledgement(self, text: str) -> str | None:
        """What is said the moment they stop; the model is told of any kind words."""
        state, mood = self.state, self.state.mood_state
        ack = acknowledgement(
            state.language, text, self._acks, self._last_ack, mood.current, fresh=fresh(state)
        )
        if ack is not None and comforting(mood.current):
            ack = as_speaker(ack, state.language, self._gender)
            mood.comforted_with = ack
        return ack

    @property
    def _gender(self) -> str:
        return self.session.configuration.receptionist.persona_gender

    def _delivery(self) -> Delivery:
        """How the receptionist sounds now. Asked for each sentence, so an alarm or a
        mood read during the reply is in the voice from the next sentence on."""
        mood, safety = self.state.mood_state, self.state.safety_state
        if not mood.enabled:
            return NEUTRAL
        if safety.decision == SafetyDecision.EMERGENCY_PROTOCOL:
            return GENTLE if safety.reason == "self_harm" else CLEAR
        return for_mood(mood.current)

    def _short_line_delivery(self) -> Delivery:
        """For the short lines replayed from the phrase cache. Only moods with their own
        recordings use them, so that nothing keeps a caller waiting for a first take."""
        return self._delivery() if comforting(self.state.mood_state.current) else NEUTRAL

    def _count_mood(self) -> None:
        mood = self.state.mood_state.current
        if mood is not self._counted_mood:
            self._counted_mood = mood
            if mood is not Mood.NEUTRAL:
                self.metrics.record_caller_mood(mood.value)

    async def _tell_unavailable_language(self) -> None:
        """Once, before the reply: this clinic does not speak the language they used."""
        languages = self.state.language_state
        heard, languages.unavailable_heard = languages.unavailable_heard, None
        if heard is None or languages.unavailable_told:
            return
        languages.unavailable_told = True
        language = self.state.language
        current = family(language)
        offered = sorted(
            (
                code
                for code in languages.policy.enabled_languages
                if registry_language(code).sarvam or code == current
            ),
            key=lambda code: code != current,
        )
        line = spoken(
            language,
            "language_offer",
            heard=name_in(heard, language),
            offer=f" {spoken(language, 'word_or')} ".join(
                name_in(code, language) for code in offered[:2]
            ),
        )
        await self._respond(self._lines(line), fillers=False)

    def _saying_goodbye(self, text: str) -> bool:
        """The caller is done ("bye", "you can cut the call", "no, thanks" after "anything
        else?") and nothing is waiting on their answer."""
        state = self.state
        if state.awaiting_confirmation or handover.pending(state) or self.transferred:
            return False
        return wants_to_end(
            text, state.last_agent_response, after_message=handover.after_message(state)
        )

    async def _goodbye(self) -> None:
        """Thank them warmly, by name when known, and hang up once they have heard it.

        Said at once, without waiting for the model: a goodbye needs no thinking.
        """
        name = self.state.caller_name
        mood = self.state.mood_state
        # "Have a lovely day!" is the wrong thing to say to someone who is grieving.
        gentle = comforting(mood.current)
        key = "farewell_gentle" if gentle else "farewell_name" if name else "farewell"
        line = spoken(
            self.state.language,
            key,
            clinic=self.session.configuration.clinic.name,
            name=name or "",
        )
        self.state.end_requested = True
        warm = WARM if mood.enabled and not gentle else self._delivery()
        await self._respond(self._lines(line), fillers=False, delivery=warm)

    @staticmethod
    async def _lines(*texts: str) -> AsyncIterator[Event]:
        for text in texts:
            yield Say(text)

    async def resume(self) -> None:
        """A noise stopped the reply and the caller said nothing: finish it."""
        unsaid, self._unsaid = self._unsaid, []
        if self.pipeline is None or not unsaid:
            return

        self.metrics.record_false_interruption()
        await self._respond(self._lines(*unsaid), fillers=False)

    async def silence(self, times: int) -> None:
        """The caller has said nothing for a while: check they are there, then let them go."""
        if self.pipeline is None or self.transferred or self.ended:
            return
        if self.state.said_farewell:
            await self._end_call("goodbye")
            return
        if times == 1:
            # A yes to "still there?" must never authorize an outstanding proposal.
            question = (
                self.state.confirmation_state.prompt if self.state.awaiting_confirmation else None
            )
            if self.state.identity_state.pending_name or handover.pending(self.state):
                question = self.state.last_agent_response
            await self._respond(
                self._lines(question or spoken(self.state.language, "still_there")), fillers=False
            )
            return
        await self._respond(
            self._lines(spoken(self.state.language, "goodbye_silent")), fillers=False
        )
        await self._end_call("caller_silent")

    async def _end_call(self, reason: str) -> None:
        """Hang up once the goodbye has been heard."""
        if self.ended or self.transferred:
            return
        self.ended = True
        try:
            await hang_up(self.settings, self.session.call, credentials=self.account)
        except (TransferError, ValueError):
            # The caller can still hang up themselves.
            logger.warning("call_hang_up_failed", extra={"reason": reason})
            self.ended = False

    async def _respond(
        self,
        source: AsyncIterator[Event],
        *,
        fillers: bool = True,
        acknowledge: str | None = None,
        delivery: Delivery | None = None,
    ) -> None:
        pipeline = self.pipeline
        if pipeline is None:
            return
        events: asyncio.Queue[Event | None] = asyncio.Queue()

        async def produce() -> None:
            try:
                async for event in source:
                    events.put_nowait(event)
            finally:
                events.put_nowait(None)

        # Each sentence's audio is made as soon as the sentence is written and played in
        # order, so the next is ready before the current one ends.
        queue: asyncio.Queue[Speech | None] = asyncio.Queue()
        # Everything queued to be said, in order; False marks a filler, not remembered.
        items: list[tuple[Speech, bool]] = []
        finished = False
        failed = False

        async def play() -> None:
            nonlocal failed
            last: Speech | None = None
            while (speech := await queue.get()) is not None:
                try:
                    # A breath between sentences said gently; a caller can speak into it.
                    breath = last.beat_after if last is not None else 0.0
                    if breath and not await pipeline.pause(breath):
                        return
                    if not await pipeline.play(speech, follow_on=True):
                        return
                    last = speech
                except TTSError as error:
                    # The speech service failed on this sentence. The call goes on: the
                    # caller can say it again, and the next reply may get through.
                    failed = True
                    logger.warning(
                        "call_speech_failed",
                        extra={
                            "error_type": error.code,
                            "provider": pipeline.tts.name,
                        },
                    )
                    return

        async def enqueue(
            text: str, *, record: bool = True, cache: bool = False, how: Delivery | None = None
        ) -> None:
            said_as = how or delivery or self._delivery()
            speech = await pipeline.prepare(text, cache=cache, delivery=said_as)
            items.append((speech, record))
            queue.put_nowait(speech)

        async def say_waiting(pick: Callable[[], str]) -> bool:
            """A short line while the lookup goes on. Lines come round again on a long
            call (on 17 Nov they had all been used after four minutes, and lookups were
            then silent), but never the same one twice running."""
            for _ in range(3):
                line = pick()
                if acked and not any(record for _, record in items):
                    # "Okay," was just said: not "Okay, let me think." straight after.
                    line = after_acknowledgement(line, self.state.language)
                if line and line != self._last_wait:
                    self._last_wait = line
                    await enqueue(line, record=False, cache=True, how=self._short_line_delivery())
                    return True
            return False

        async def say_filler() -> bool:
            def pick() -> str:
                self._fillers += 1
                return filler(self.state.language, self._fillers)

            return await say_waiting(pick)

        async def say_holding() -> bool:
            def pick() -> str:
                self._holds += 1
                return holding(self.state.language, self._holds)

            return await say_waiting(pick)

        # The reply is written in the background so the first sentence can be spoken
        # while the next is still on its way.
        producer = asyncio.create_task(produce())
        player = asyncio.create_task(play())
        handoff: Handoff | None = None
        message_failed = False
        replace_promise = False
        done: Done | None = None
        # When a short "let me check" fills the silence, if nothing has been said by then.
        # At most one per reply.
        fill_at: float | None = monotonic() + FILLER_AFTER_SECONDS if fillers else None
        ack_at: float | None = monotonic() + ACK_AFTER_SECONDS if acknowledge else None
        # After the first waiting line, while nothing of the answer has been said.
        hold_at: float | None = None
        holds = 0
        narrated = False
        acked = False

        def answering() -> bool:
            return any(record for _, record in items)

        def follows_ack(text: str) -> str:
            """Nothing recorded said yet after the acknowledgement: no second "Sure,"."""
            if not acked or any(record for _, record in items):
                return text
            return after_acknowledgement(text, self.state.language)

        try:
            while True:
                deadlines = [at for at in (ack_at, fill_at, hold_at) if at is not None]
                try:
                    wait = max(0.0, min(deadlines) - monotonic()) if deadlines else None
                    async with asyncio.timeout(wait):
                        event = await events.get()
                except TimeoutError:
                    # A delayed event loop can wake both the timer and producer together.
                    # Give a ready answer or lookup priority over another TTS request.
                    await asyncio.sleep(0)
                    if not events.empty():
                        continue
                    # Whichever was due first; a timer can wake a little early.
                    due = min(deadlines)
                    if hold_at is not None and hold_at == due:
                        hold_at = None
                        if fillers and not answering() and holds < MAX_HOLDS:
                            holds += 1
                            await say_holding()
                            if holds < MAX_HOLDS:
                                hold_at = monotonic() + HOLD_AFTER_SECONDS
                        continue
                    if ack_at is not None and (fill_at is None or ack_at <= fill_at):
                        ack_at = None
                        if acknowledge and not items:
                            acked = True
                            self._acks += 1
                            self._last_ack = acknowledge
                            await enqueue(
                                acknowledge,
                                record=False,
                                cache=True,
                                how=self._short_line_delivery(),
                            )
                        continue
                    fill_at = None
                    if await say_filler():
                        hold_at = monotonic() + HOLD_AFTER_SECONDS
                    continue
                if event is None:
                    break
                if isinstance(event, Say):
                    if replace_promise:
                        event = Say(
                            spoken(self.state.language, "message_failed"), urgent=event.urgent
                        )
                        replace_promise = False
                    if (
                        fillers
                        and not event.urgent
                        and not any(record for _, record in items)
                        and announces_lookup(event.text)
                    ):
                        # The server says that itself, in the call's language, as the
                        # lookup starts.
                        continue
                    fill_at = ack_at = hold_at = None
                    if event.urgent:
                        # A safety alarm: whatever is still queued or playing gives way.
                        player.cancel()
                        with suppress(asyncio.CancelledError):
                            await player
                        for speech, _ in items:
                            if not speech.played:
                                speech.cancel()
                        items = [(speech, record) for speech, record in items if speech.played]
                        queue = asyncio.Queue()
                        alarm = await pipeline.prepare(event.text, delivery=self._delivery())
                        items.append((alarm, True))
                        await pipeline.play(alarm)
                        player = asyncio.create_task(play())
                        continue
                    text = follows_ack(event.text)
                    if text:
                        await enqueue(text)
                elif isinstance(event, Working):
                    if not narrated and not any(record for _, record in items):
                        # Nothing said yet: say what is being looked up, as a person would.
                        line = narration(
                            event.tool,
                            event.arguments,
                            self.state.language,
                            directory=self.session.directory,
                            timezone=self.session.configuration.clinic.timezone,
                            used=self._said_lines,
                        )
                        if line is not None:
                            narrated = True
                            ack_at = fill_at = None
                            line = follows_ack(line)
                            if line:
                                await enqueue(line, record=False)
                                hold_at = monotonic() + HOLD_AFTER_SECONDS
                    elif fillers and not answering() and hold_at is None and holds < MAX_HOLDS:
                        # Another lookup in the same reply, with something said already.
                        hold_at = monotonic() + HOLD_AFTER_SECONDS
                elif isinstance(event, Handoff):
                    # A callback must be committed before we promise it. A live
                    # redirect must still wait until the caller hears the introduction.
                    if event.reason == "unavailable" or (
                        event.reason == "requested"
                        and self.state.safety_state.decision == SafetyDecision.ESCALATE
                    ):
                        message_failed = await self._hand_over(pipeline, event) is False
                        replace_promise = message_failed
                    else:
                        handoff = event
                elif isinstance(event, Done):
                    done = (
                        replace(
                            event,
                            outcome="unavailable",
                            error="message_failed",
                            reply=spoken(self.state.language, "message_failed"),
                        )
                        if message_failed
                        else event
                    )
            queue.put_nowait(None)
            await player
            # The reply is over once the caller has heard its last word; a barge-in
            # before then still counts as talking over it.
            await pipeline.wait_played()
            finished = not failed and all(speech.played for speech, record in items if record)
        finally:
            # The caller spoke over the reply, or hung up: stop writing it at once.
            for task in (producer, player):
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            for speech, _ in items:
                speech.cancel()
            self._remember(items, pipeline.interrupted_at, failed)
            self._count_mood()
            with suppress(Exception):
                await self.store.save(self.state, self.store_ttl_seconds)
            first_sound = self._first_audio(items)
            if first_sound is not None:
                self.metrics.record_first_audio(first_sound)
            first_audio = self._first_audio(
                [(speech, record) for speech, record in items if record]
            )
            self._turn_started = None
            if done is not None:
                self.metrics.record_llm_latency(float(done.total_ms), done.model or "model")
                await record_turn(
                    self.sessions,
                    self.session,
                    done,
                    first_audio_ms=first_audio,
                    interrupted=not finished,
                )
            self._keep_summary()
        if handoff is not None:
            await self._hand_over(pipeline, handoff)
        # A goodbye with a note for the team (the model kept failing) ends the call too,
        # and so does the model's own goodbye to a caller who was closing: they have both
        # said it, and nobody waits on the line for the other to hang up.
        closed = self.state.said_farewell and self._caller_closing
        if finished and (self.state.end_requested or closed) and not self.transferred:
            await self._end_call("goodbye")

    def _first_audio(self, items: list[tuple[Speech, bool]]) -> int | None:
        """Measure first sound for telemetry and first answer separately for analytics."""
        started = self._turn_started
        heard = [speech.started_at for speech, _ in items if speech.started_at is not None]
        if started is None or not heard:
            return None
        return max(0, int((min(heard) - started) * 1000))

    def _keep_summary(self) -> None:
        """Summarize, in the background, turns that have moved out of the model's view."""
        if self.summarizer is None or (self._summarizing and not self._summarizing.done()):
            return
        if pending := pending_summary(self.state):
            self._summarizing = asyncio.create_task(
                refresh_summary(self.summarizer, self.state, *pending, SUMMARY_SECONDS)
            )

    def _remember(
        self,
        items: list[tuple[Speech, bool]],
        stopped_at: float | None,
        failed: bool = False,
    ) -> None:
        """Only what the caller actually heard counts as having been said.

        A sentence they talked over is kept as far as they heard it, and the model is
        told the rest went unsaid, so it neither repeats the whole reply nor assumes
        the caller heard the end of it.
        """
        heard: list[str] = []
        unsaid: list[str] = []
        cut = False
        for speech, record in items:
            if not record:
                continue
            if speech.played:
                heard.append(speech.text)
                continue
            if unsaid or speech.started_at is None:
                unsaid.append(speech.text)
                continue
            if stopped_at is None or stopped_at < speech.started_at:
                # No matching playback acknowledgment. Do not invent a heard transcript.
                unsaid.append(speech.text)
                continue
            # Talked over while it played.
            cut = True
            partial = speech.heard(stopped_at)
            if partial:
                heard.append(partial + " —")
            unsaid.append(speech.text)
        if heard:
            text = " ".join(heard)
            ConversationStateManager.record_agent_response(self.state, text)
            self.state.append_transcript_turn("agent", text)
            self.state.said_farewell = says_farewell(text)
        # A reply cut off before a word of it played was never said at all, unless the
        # voice failed on it: then the caller is waiting for it.
        cut = cut or bool(
            unsaid and (heard or failed or self.state.awaiting_confirmation or stopped_at is None)
        )
        self.state.reply_cut_off = cut
        self.state.unsaid = " ".join(unsaid)[:1000] if cut else None
        self._unsaid = unsaid if cut else []

    async def _hand_over(self, pipeline: VoicePipeline, handoff: Handoff) -> bool | None:
        safety = self.state.safety_state
        if handoff.reason == "emergency":
            if not safety.event_recorded:
                safety.event_recorded = True
                self.metrics.record_emergency(safety.source or "rule")
                await self._audit(AuditAction.EMERGENCY_DETECTED)
                await self._ticket("emergency", priority="urgent")
            return
        if handoff.reason == "unavailable":
            # The reply could not be finished; the team calls the person back.
            return await self._ticket("unavailable")
        if safety.transfer_attempted:
            # Tried once already this call: the team has the request (one ticket per
            # reason), and the conversation goes on instead of repeating the hand-over.
            if not self.transferred:
                self._carry_on()
            return
        # The caller has agreed by now (see app.safety.handover).
        targets = (
            handover.targets_now(self.session.configuration, self.state)
            if safety.decision == SafetyDecision.TRANSFER
            else []
        )
        target = handover.choose(targets, safety.transfer_target)
        await self._audit(AuditAction.HUMAN_TRANSFER_REQUESTED)
        # A ticket either way: if the transfer fails, or nobody picks up, the request
        # is still waiting for the team.
        saved = await self._ticket(handoff.reason)
        safety.transfer_attempted = target is not None or saved
        if target is None:
            self.metrics.record_human_transfer("unavailable")
            self._carry_on()
            return saved
        safety.transfer_target = target.name
        hooks = (
            f"{self.settings.telephony_public_base_url}/webhooks/v1/{self.account.provider}/"
            f"{self.session.tenant_id}/{self.session.conversation_id}"
        )
        try:
            await transfer_call(
                self.settings,
                self.session.call,
                target.number,
                credentials=self.account,
                whisper_url=hooks + "/whisper",
                action_url=hooks + "/transfer-result",
            )
        except TransferError:
            self.metrics.record_human_transfer("failed")
            self._carry_on()
            await pipeline.speak(
                transfer_failed_message(self.state.language), delivery=self._delivery()
            )
            await self._audit(AuditAction.HUMAN_TRANSFER_FAILED)
            return
        safety.transfer_confirmed = True
        self.transferred = True
        self.metrics.record_human_transfer("redirected")
        await self._audit(AuditAction.HUMAN_TRANSFER_REDIRECTED)
        with suppress(Exception):
            # Read back if staff do not pick up and the call returns here.
            await self.store.save(self.state, self.store_ttl_seconds)

    def _carry_on(self) -> None:
        """Nobody could be put through: the team has the request, the call goes on."""
        safety = self.state.safety_state
        safety.decision = SafetyDecision.CONTINUE
        safety.transfer_offered = False
        self.state.active_flow_state.reset()

    async def _audit(self, action: AuditAction) -> None:
        try:
            await self.service.record_safety_event(self.session.call, action)
        except (SQLAlchemyError, ApplicationError):
            logger.warning(
                "safety_audit_failed", extra={"call_id": str(self.session.conversation_id)}
            )

    async def _ticket(self, reason: str, *, priority: str = "high") -> bool:
        identity = self.state.identity_state
        try:
            async with self.sessions.begin() as database:
                await set_tenant_scope(database, self.session.tenant_id)
                await open_ticket(
                    database,
                    self.session.tenant_id,
                    source="call",
                    subject=TICKETS[reason],
                    description=(
                        self.state.safety_state.handoff_note
                        or self.state.last_caller_utterance
                        or ""
                    )[:500],
                    priority=priority,
                    patient_id=identity.patient_id if identity.is_verified else None,
                    contact=self.session.contact,
                    call_id=self.session.conversation_id,
                    dedupe_key=f"call:{self.session.conversation_id}:{reason}",
                    author="assistant",
                )
            self.tickets += 1
            return True
        except SQLAlchemyError:
            logger.error(
                "call_ticket_not_opened", extra={"call_id": str(self.session.conversation_id)}
            )
            return False
