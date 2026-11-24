"""A missed call: someone rang and hung up before saying anything.

The team gets a ticket to call them back (one per number per day). A clinic that
turned it on also texts them that it missed them and that they can reply there, from
the number they called. Nothing is said to a number that asked for no texts.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.wording import spoken
from app.auth.context import ActorType, RequestContext
from app.notifications.repository import MessageRepository
from app.notifications.templates import SMS_LIMIT
from app.patients.models import Patient
from app.postcall.schemas import PostCallInput
from app.settings.store import load_settings
from app.tickets.service import open_ticket


def was_missed(snapshot: PostCallInput | None) -> bool:
    """Nothing from the caller on the call: no transcript, or no caller turn in it."""
    return snapshot is None or not any(turn.speaker == "caller" for turn in snapshot.turns)


async def follow_up_missed_call(
    session: AsyncSession,
    tenant_id: UUID,
    call_id: UUID,
    caller: str,
    line: str | None,
    ended_at: datetime,
) -> None:
    """In the worker's transaction, which holds the tenant scope."""
    day = ended_at.date().isoformat()
    await open_ticket(
        session,
        tenant_id,
        source="call",
        subject="Missed call: please call them back",
        description=(
            f"{caller} called and hung up before saying anything. They may still need help."
        ),
        category="missed_call",
        contact=caller,
        call_id=call_id,
        dedupe_key=f"missed:{caller}:{day}",
    )
    settings = await load_settings(session, tenant_id)
    if not settings.notifications.missed_call_text_enabled or line is None:
        return
    opted_out = await session.scalar(
        select(Patient.id).where(
            Patient.tenant_id == tenant_id,
            Patient.phone == caller,
            Patient.sms_opt_out.is_(True),
        )
    )
    if opted_out is not None:
        return
    language = settings.receptionist.languages.default_language
    context = RequestContext(uuid4(), tenant_id, None, ActorType.SYSTEM)
    await MessageRepository(session, context).enqueue(
        channel="sms",
        kind="missed_call",
        recipient=caller,
        sender=line,
        body=spoken(language, "missed_call_text", clinic=settings.clinic.name)[:SMS_LIMIT],
        dedupe_key=f"missed:{caller}:{day}",
    )
