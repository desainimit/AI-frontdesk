"""Find text conversations whose reply was lost and answer them."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.runtime import AssistantRuntime
from app.appointments.waitlist import WaitlistOpening, offer_freed_time
from app.auth.context import ActorType, RequestContext
from app.core.database.rls import verify_runtime_role
from app.core.database.unit_of_work import UnitOfWork
from app.messaging.service import TextAssistant

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 20
# People often send two or three short texts in a row; they are answered as one.
SETTLE_SECONDS = 2.0


async def answer_soon(runtime: AssistantRuntime, tenant_id: UUID, conversation_id: UUID) -> None:
    """Answer a thread shortly after its message arrived, and again while more keep coming."""
    await asyncio.sleep(SETTLE_SECONDS)
    assistant = TextAssistant(runtime)
    try:
        for _ in range(3):
            if not await assistant.answer(tenant_id, conversation_id):
                return
    except Exception:
        # The recovery loop below picks the thread up again.
        logger.warning("text_turn_not_started", extra={"conversation_id": str(conversation_id)})


async def answer_lost_texts(runtime: AssistantRuntime) -> None:
    """Runs for the life of the API process. A turn normally starts as its message
    arrives; this catches the ones a restart or a crash left unanswered."""
    assistant = TextAssistant(runtime)
    while True:
        await asyncio.sleep(CHECK_EVERY_SECONDS)
        try:
            for tenant_id, conversation_id in await assistant.backlog():
                await assistant.answer(tenant_id, conversation_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("lost_text_recovery_failed")
        try:
            await advance_offers(runtime.sessions)
        except Exception:
            logger.warning("waitlist_poll_failed")


async def advance_offers(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        await verify_runtime_role(session)
        await session.execute(text("SELECT set_config('app.waitlist_backlog', 'on', true)"))
        due = (
            await session.execute(
                select(
                    WaitlistOpening.tenant_id,
                    WaitlistOpening.appointment_id,
                    WaitlistOpening.version,
                    WaitlistOpening.due_at,
                )
                .where(WaitlistOpening.due_at <= func.now())
                .order_by(WaitlistOpening.due_at)
                .limit(20)
            )
        ).all()
    for tenant_id, appointment_id, version, due_at in due:
        unchanged = (
            WaitlistOpening.tenant_id == tenant_id,
            WaitlistOpening.appointment_id == appointment_id,
            WaitlistOpening.version == version,
            WaitlistOpening.due_at == due_at,
        )
        context = RequestContext(uuid4(), tenant_id, None, ActorType.SYSTEM)
        try:
            async with UnitOfWork(sessions).transaction(context) as tx:
                db = tx.appointments.session
                opening = await db.scalar(
                    select(WaitlistOpening)
                    .where(
                        *unchanged,
                    )
                    .with_for_update(skip_locked=True)
                )
                if not opening:
                    continue
                tenant = await tx.tenants.current()
                visit = await tx.appointments.get(appointment_id)
                if not (
                    tenant
                    and tenant[0].is_active
                    and tenant[0].service_state == "live"
                    and visit
                    and (opening.starts_at is not None or visit.status == "cancelled")
                    and await offer_freed_time(context, tx, visit, opening)
                ):
                    await db.delete(opening)
        except Exception:
            logger.warning("waitlist_round_failed")
            try:
                async with UnitOfWork(sessions).transaction(context) as tx:
                    await tx.appointments.session.execute(
                        update(WaitlistOpening)
                        .where(*unchanged)
                        .values(due_at=func.now() + timedelta(minutes=5))
                    )
            except Exception:
                logger.warning("waitlist_backoff_failed")
