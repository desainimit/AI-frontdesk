"""The one background process: every queue is drained here under the worker login.

Run: python -m app.worker. WORKER_DATABASE_URL must be the restricted worker login,
never the API login or the schema owner.
"""

import argparse
import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from types import FrameType
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# Every table must be registered in this process: queue rows reference tables whose
# models no queue imports by itself.
import app.core.database.models  # noqa: F401  # pyright: ignore[reportUnusedImport]
from app.ai.runtime import models_for
from app.calendar_sync.sync import CalendarSync
from app.core.database.session import Database
from app.core.logging import configure_logging
from app.core.redis import RedisClient
from app.core.security.encryption import SecretCipher
from app.core.settings import Settings
from app.core.telemetry import Telemetry
from app.events.processor import EventProcessor
from app.events.providers import RetryPolicy
from app.events.store import OutboxStore, verify_worker_role
from app.identity.mail import deliver_one
from app.integrations.resolver import IntegrationUnavailableError, TenantIntegrationResolver
from app.knowledge.embeddings import open_embedder
from app.knowledge.storage import build_storage
from app.knowledge.worker import KnowledgeWorker
from app.maintenance.retention import sweep_transcripts
from app.notifications.delivery import MessageDelivery
from app.platform.connections import REFRESH_SECONDS, refresh_platform
from app.platform.health import (
    AI_KEY_EVERY_SECONDS,
    WORKER_EVERY_SECONDS,
    PlatformKeyCheck,
    record_worker_status,
)
from app.platform.reconcile import NumberRental, UsageReconciler
from app.postcall.summary import write_summary
from app.workflows.activities import WorkflowActivities
from app.workflows.runner import JobRunner
from app.workflows.store import WorkflowIntentStore

logger = logging.getLogger("app.worker")

Step = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class Queue:
    """One source of work. ``step`` returns False when there is nothing to do now."""

    name: str
    step: Step
    idle_seconds: float


async def drain(queue: Queue, stop: asyncio.Event, *, once: bool = False) -> None:
    while not stop.is_set():
        try:
            worked = await queue.step()
        except (DBAPIError, PoolTimeoutError, RedisError, OSError, TimeoutError) as failure:
            # An unreachable dependency leaves leases recoverable; the queue retries.
            # Anything else, including a mapping error, is a defect and must surface.
            logger.error(
                "worker_dependency_unavailable",
                extra={"dependency": queue.name, "error_type": type(failure).__name__},
            )
            worked = False
        if once:
            return
        if not worked:
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=queue.idle_seconds)


async def build_queues(settings: Settings, stack: AsyncExitStack) -> list[Queue]:
    """Open shared resources and verify the login before any queue is touched."""
    if settings.worker_database_url is None:
        raise ValueError("Configure a separate WORKER_DATABASE_URL")
    database = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
    stack.push_async_callback(database.close)
    redis = RedisClient(settings)
    stack.push_async_callback(redis.close)
    telemetry = Telemetry(settings, "ai-frontdesk-worker")
    stack.push_async_callback(telemetry.close)
    sessions = database.session_factory

    outbox = OutboxStore(sessions, 90)
    try:
        await outbox.check()
    except Exception as failure:
        logger.error(
            "worker_dependency_unavailable",
            extra={"dependency": "postgresql", "error_type": type(failure).__name__},
        )
        raise
    # Appointment changes go to the provider's own calendar, when one is connected.
    calendars = CalendarSync(sessions, settings)
    events = EventProcessor(
        outbox,
        calendars,
        retry=RetryPolicy(max_attempts=5),
        timeout_seconds=10,
        telemetry=telemetry,
    )
    summary_resolver = TenantIntegrationResolver(sessions, settings, role_check=verify_worker_role)

    async def summarize(
        tenant_id: UUID, call_id: UUID, lines: list[dict[str, str]], facts: dict[str, Any]
    ) -> tuple[str, Any, str, str] | None:
        try:
            models = await models_for(settings, summary_resolver, tenant_id)
        except IntegrationUnavailableError:
            return None
        try:
            async with asyncio.timeout(30):
                written = await write_summary(models.quick, lines, facts)
            # The quick model reports its use to the set's meter.
            usage, paid_by = models.meter.take(), models.meter.paid_by
            model = str(getattr(models.quick, "model", "") or "")
            return written.text(), usage, model, paid_by
        finally:
            await models.close()

    jobs = JobRunner(
        WorkflowIntentStore(sessions), WorkflowActivities(sessions, summarize=summarize)
    )
    try:
        await redis.ping()
    except Exception as failure:
        logger.error(
            "worker_dependency_unavailable",
            extra={"dependency": "redis", "error_type": type(failure).__name__},
        )
        raise
    queues = [
        Queue("outbox", events.process_one, 1),
        Queue("jobs", jobs.process_one, 1),
    ]
    # Provider accounts are saved by a platform administrator; keep this process current.
    await refresh_platform(settings, sessions)

    async def refresh() -> bool:
        await refresh_platform(settings, sessions)
        return False

    async def mail() -> bool:
        # Mail waits in its queue until an email server is configured.
        return await deliver_one(sessions, settings) if settings.mail_enabled else False

    if settings.secret_encryption_keys.get_secret_value():
        # Fail at start, not on the first message, when the keyring is unusable.
        SecretCipher(settings.secret_encryption_keys, settings.secret_encryption_active_key)
    queues += [Queue("platform", refresh, REFRESH_SECONDS), Queue("mail", mail, 2)]
    # Old call transcripts go once an hour, by each clinic's own retention setting.
    queues.append(Queue("retention", lambda: sweep_transcripts(sessions), 3600))
    # Each job opens the embedder for its own tenant, so the worker starts even when no
    # model key is configured yet; such a job fails visibly instead.
    resolver = TenantIntegrationResolver(sessions, settings, role_check=verify_worker_role)
    knowledge = KnowledgeWorker(
        sessions,
        build_storage(settings),
        None,
        tenant_embedder=lambda tenant_id: open_embedder(settings, resolver, tenant_id),
    )
    queues.append(Queue("knowledge", knowledge.process_one, 2))
    # Patient messages: confirmations at once, reminders when they fall due.
    messages = MessageDelivery(sessions, settings, resolver)
    queues.append(Queue("messages", messages.deliver_one, 2))
    # What providers put in their own calendars, read back every few minutes.
    queues.append(Queue("calendars", calendars.pull_one, 20))
    # What Twilio actually charged for each call leg and text, and each number's rent.
    reconciler = UsageReconciler(sessions, settings, resolver)
    queues.append(Queue("usage_prices", reconciler.check_one, 30))
    queues.append(
        Queue("number_rental", NumberRental(sessions, settings, resolver).charge_one, 3600)
    )
    # Whether the platform's AI key still works, before a caller finds out it does not.
    key_check = PlatformKeyCheck(settings)
    queues.append(Queue("ai_key", key_check.run, AI_KEY_EVERY_SECONDS))
    # What these queues look like, written down for the platform's health page.
    queues.append(
        Queue(
            "health",
            lambda: record_worker_status(sessions, lambda: {"ai_key": key_check.state}),
            WORKER_EVERY_SECONDS,
        )
    )
    return queues


async def run(settings: Settings, *, once: bool = False, check: bool = False) -> None:
    stop = asyncio.Event()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, request_stop)
    async with AsyncExitStack() as stack:
        queues = await build_queues(settings, stack)
        if check:
            return
        logger.info("worker_started")
        try:
            # A queue that fails outside the handled dependency errors stops the
            # process, so the orchestrator restarts it instead of running half a worker.
            async with asyncio.TaskGroup() as group:
                for queue in queues:
                    group.create_task(drain(queue, stop, once=once), name=queue.name)
        finally:
            logger.info("worker_stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run each queue once and exit")
    parser.add_argument("--check", action="store_true", help="verify access and exit")
    args = parser.parse_args()
    settings = Settings.from_environment()
    configure_logging(settings.log_level)
    try:
        asyncio.run(run(settings, once=args.once, check=args.check))
    except BaseException as failure:
        if isinstance(failure, (KeyboardInterrupt, SystemExit)):
            raise
        # Exception text can carry connection strings; only the type is logged.
        logger.error("worker_failed", extra={"error_type": type(failure).__name__})
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
