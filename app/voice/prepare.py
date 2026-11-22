"""Work for a call done while the phone service is still opening its audio.

Twilio takes about a second between our answer to its webhook and the call's audio
arriving. The clinic's settings, its directory (with the caller's name) and the line
dialled are read in that second instead of after it, so the greeting starts sooner. The
stream picks the result up by the call's id; a stream that lands on another server, or
comes too late, simply reads them itself.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from uuid import UUID

from app.calls.numbers import Line
from app.knowledge.digest import ClinicKnowledge
from app.settings.schemas import ClinicConfiguration
from app.voice.keyterms import ClinicDirectory

logger = logging.getLogger(__name__)

# A call whose audio has not arrived by then is not waited for.
KEEP_SECONDS = 30
MAX_WAITING = 500


@dataclass(frozen=True)
class CallPrep:
    configuration: ClinicConfiguration
    directory: ClinicDirectory
    line: Line
    knowledge: ClinicKnowledge


class CallPreparations:
    """The preparations of calls ringing on this server, by call id."""

    def __init__(self, keep_seconds: float = KEEP_SECONDS) -> None:
        self._keep = keep_seconds
        self._items: dict[UUID, tuple[float, asyncio.Task[CallPrep]]] = {}

    def start(self, call_id: UUID, prepare: Callable[[], Awaitable[CallPrep]]) -> None:
        self._sweep()
        if call_id in self._items or len(self._items) >= MAX_WAITING:
            return

        async def run() -> CallPrep:
            return await prepare()

        self._items[call_id] = (monotonic() + self._keep, asyncio.create_task(run()))

    async def take(self, call_id: UUID, wait_seconds: float) -> CallPrep | None:
        """The call's preparation, or None when there is none here, it failed, or it is
        not ready within `wait_seconds`; the stream then reads what it needs itself."""
        item = self._items.pop(call_id, None)
        if item is None:
            return None
        task = item[1]
        try:
            async with asyncio.timeout(wait_seconds):
                return await asyncio.shield(task)
        except TimeoutError:
            task.cancel()
            logger.warning("call_preparation_late", extra={"call_id": str(call_id)})
        except Exception as error:
            logger.warning(
                "call_preparation_failed",
                extra={"call_id": str(call_id), "error_type": type(error).__name__},
            )
        return None

    def _sweep(self) -> None:
        now = monotonic()
        for call_id, (until, task) in list(self._items.items()):
            if until > now:
                continue
            del self._items[call_id]
            if task.done():
                if not task.cancelled():
                    # Read, so a failure is not reported again as never retrieved.
                    task.exception()
            else:
                task.cancel()

    def __len__(self) -> int:
        return len(self._items)
