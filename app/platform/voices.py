"""Which ElevenLabs voices clinics on the platform's voice account may choose.

Nothing listed means every voice of that account, as before. A clinic with its own
voice account always sees its own voices. Listing voices and their samples is free.
"""

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent, PlatformVoice
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.voice.voices import VoiceOption, list_voices, platform_voice_key

MAX_ALLOWED = 100


class AllowedVoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(pattern=r"^[A-Za-z0-9]{20}$")
    name: str = Field(min_length=1, max_length=100)


class SaveVoices(BaseModel):
    model_config = ConfigDict(extra="forbid")
    voices: list[AllowedVoice] = Field(max_length=MAX_ALLOWED)


class VoicesView(BaseModel):
    # The platform voice account's voices; empty when it isn't ElevenLabs or can't list.
    catalog: list[VoiceOption]
    # Empty: clinics may choose any voice in the catalog.
    allowed: list[AllowedVoice]


async def allowed_ids(session: AsyncSession) -> set[str]:
    return set(await session.scalars(select(PlatformVoice.voice_id)))


class PlatformVoiceService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self._sessions, self._settings = sessions, settings

    async def get(self, context: PlatformContext) -> VoicesView:
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            allowed = await _allowed(db)
        key = platform_voice_key(self._settings)
        return VoicesView(catalog=await list_voices(key) if key else [], allowed=allowed)

    async def save(self, context: PlatformContext, command: SaveVoices) -> VoicesView:
        """Replace the list. Clinics keep a voice they already picked until they change it."""
        require_platform_permission(context, PlatformPermission.TENANT_UPDATE)
        unique = {voice.id: voice for voice in command.voices}
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            await db.execute(delete(PlatformVoice))
            db.add_all(
                PlatformVoice(voice_id=voice.id, name=voice.name) for voice in unique.values()
            )
            db.add(
                PlatformAuditEvent(
                    user_id=context.user_id, action="voices_saved", request_id=context.request_id
                )
            )
            await db.flush()
            allowed = await _allowed(db)
        key = platform_voice_key(self._settings)
        return VoicesView(catalog=await list_voices(key) if key else [], allowed=allowed)


async def _allowed(db: AsyncSession) -> list[AllowedVoice]:
    rows = await db.scalars(
        select(PlatformVoice).order_by(PlatformVoice.name, PlatformVoice.voice_id)
    )
    return [AllowedVoice(id=row.voice_id, name=row.name) for row in rows]
