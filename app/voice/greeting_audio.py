"""The greeting's audio, made after a clinic changes it instead of on the next call.

A greeting is kept once made (see phrases.py), but the first call after the greeting,
the voice or the clinic's name changes would wait for it to be made again. A minute
after such a save, once the clinic has stopped editing, the lines of the opening in
the clinic's main language are made and kept. Lines already kept are not made again,
so a save that changes nothing in them costs nothing.
"""

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import FastAPI

from app.ai.wording import spoken
from app.core.database.rls import set_tenant_scope
from app.settings.store import load_settings
from app.voice.audio import ulaw_speech
from app.voice.opening import opening
from app.voice.pipeline import phrase_parts

if TYPE_CHECKING:
    from app.voice.pipeline import PhraseStore

logger = logging.getLogger(__name__)

# Saves within this long of each other make the greeting once, after the last.
WARM_AFTER_SECONDS = 60.0
# Sections whose changes can change what the opening says or sounds like.
GREETING_SECTIONS = {"clinic", "receptionist"}


class GreetingWarmer:
    """One waiting job per clinic on this server; a newer save replaces the older."""

    def __init__(self, delay: float = WARM_AFTER_SECONDS) -> None:
        self._delay = delay
        self._jobs: dict[UUID, asyncio.Task[None]] = {}

    def schedule(self, app: FastAPI, tenant_id: UUID) -> None:
        waiting = self._jobs.pop(tenant_id, None)
        if waiting is not None:
            waiting.cancel()
        job = asyncio.create_task(self._later(app, tenant_id))
        self._jobs[tenant_id] = job
        job.add_done_callback(lambda done: self._forget(tenant_id, done))

    def _forget(self, tenant_id: UUID, job: asyncio.Task[None]) -> None:
        if self._jobs.get(tenant_id) is job:
            del self._jobs[tenant_id]

    async def _later(self, app: FastAPI, tenant_id: UUID) -> None:
        await asyncio.sleep(self._delay)
        try:
            async with asyncio.timeout(60):
                made = await warm_greeting(app, tenant_id)
            logger.info("greeting_audio_made", extra={"tenant_id": str(tenant_id), "lines": made})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The next call makes the greeting itself, as before.
            logger.warning(
                "greeting_audio_failed",
                extra={"tenant_id": str(tenant_id), "error_type": type(error).__name__},
            )

    async def close(self) -> None:
        jobs, self._jobs = list(self._jobs.values()), {}
        for job in jobs:
            job.cancel()
        for job in jobs:
            with suppress(asyncio.CancelledError, Exception):
                await job


def greeting_warmer(app: FastAPI) -> GreetingWarmer:
    warmer = getattr(app.state, "greeting_warmer", None)
    if not isinstance(warmer, GreetingWarmer):
        warmer = app.state.greeting_warmer = GreetingWarmer()
    return warmer


async def warm_greeting(app: FastAPI, tenant_id: UUID) -> int:
    """Make and keep the opening lines not kept yet. Returns how many were made."""
    from app.api.telephony import phrase_cache, resolve_call_providers
    from app.safety.numbers import clinic_country

    settings = app.state.settings
    database = app.state.resources.database
    async with database.session_factory.begin() as session:
        await set_tenant_scope(session, tenant_id)
        configuration = await load_settings(session, tenant_id)
    if not configuration.calls.enabled:
        return 0
    receptionist = configuration.receptionist
    country = clinic_country(configuration.clinic.phone, configuration.clinic.timezone)
    providers = await resolve_call_providers(
        app, settings, tenant_id, receptionist.languages, country
    )
    tts = providers.tts
    redis = getattr(getattr(app.state, "resources", None), "redis", None)
    phrases: PhraseStore = phrase_cache(app, redis, tenant_id)
    # The same choice of voice the call makes (telephony.run_media).
    voice_id = (
        receptionist.voice_id or None
        if tts.name in {"elevenlabs", "language_router", "sarvam_router"}
        else None
    )
    language = receptionist.languages.default_language
    lines = opening(
        receptionist.greeting_in(language, configuration.clinic.name),
        hello=None,
        closed=spoken(language, "closed_now"),
        disclosure=receptionist.disclosure_in(language),
    )
    made = 0
    try:
        for line in lines:
            if not line.cache or not line.text.strip():
                continue
            voice, spoken_language, said = phrase_parts(tts, voice_id, language, line.text)
            if await phrases.get(voice, spoken_language or "", line.text):
                continue
            audio = bytearray()
            async for frame in ulaw_speech(tts, said, voice_id, spoken_language):
                audio.extend(frame)
            await phrases.put(voice, spoken_language or "", line.text, bytes(audio))
            made += 1
    finally:
        for model in providers.models.owned:
            with suppress(Exception):
                await model.close()
        if tts is not getattr(app.state, "tts_provider", None):
            release = getattr(tts, "aclose", None)
            if release is not None:
                with suppress(Exception):
                    await release()
    return made
