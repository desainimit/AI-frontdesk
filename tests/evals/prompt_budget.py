"""Run python -m tests.evals.prompt_budget for a synthetic offline input estimate."""

import json
import statistics
import time
import tracemalloc
from dataclasses import asdict
from unittest.mock import MagicMock
from uuid import UUID

from app.ai.catalog import ALL_TOOLS
from app.ai.llm.models import profile
from app.ai.prompts import prompt_parts
from app.ai.session import Channel, Session
from app.ai.tools.toolbox import build_tools
from app.conversation.manager import ConversationStateManager
from app.knowledge.digest import NONE
from app.knowledge.parsing import approximate_tokens
from app.settings.defaults import default_settings


def measure(channel: Channel, staff: int = 1, services: int = 1) -> None:
    uid = UUID(int=1)
    state = ConversationStateManager.create_initial_state(uid, uid, "CA" + "0" * 32)
    directory = {
        "doctors": [
            {"name": "Dr Rao" if i == 1 else f"Doctor {i}", "id": str(UUID(int=i))}
            for i in range(1, staff + 1)
        ],
        "services": [
            {"name": "Consultation" if i == 1 else f"Service {i}", "id": str(UUID(int=staff + i))}
            for i in range(1, services + 1)
        ],
    }
    session = Session(
        uid,
        uid,
        channel,
        uid,
        default_settings("Lotus Clinic"),
        ALL_TOOLS,
        directory=directory,
        knowledge=NONE,
    )
    registry, _, _ = build_tools(MagicMock(), MagicMock())

    def parts() -> tuple[str, str, str]:
        fixed, notes = prompt_parts(session, state)
        tools = json.dumps(
            [asdict(tool) for tool in registry.specs(session)], separators=(",", ":")
        )
        return fixed, notes, tools

    sample = parts()
    times: list[float] = []
    for _ in range(100):
        start = time.perf_counter()
        parts()
        times.append((time.perf_counter() - start) * 1000)
    tracemalloc.start()
    try:
        parts()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    tokens = approximate_tokens("".join(sample))
    rates = profile("gemini-3.5-flash-lite")
    print(
        json.dumps(
            {
                "channel": channel,
                "staff": staff,
                "services": services,
                "system_notes_tools_chars": list(map(len, sample)),
                "estimated_tokens": tokens,
                "estimated_uncached_input_usd": rates.cost(tokens, 0) if rates else None,
                "assembly_p50_ms": round(statistics.median(times), 3),
                "peak_python_bytes": peak,
            }
        )
    )


if __name__ == "__main__":
    for staff, services in ((1, 1), (6, 18), (20, 40)):
        measure("voice", staff, services)
        measure("sms", staff, services)
    measure("test")
