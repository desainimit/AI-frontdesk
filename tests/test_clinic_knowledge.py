"""The clinic's documents reach the receptionist: whole in the instructions when they
fit, searched by meaning and by words when they do not. No database or model is used;
the searches are stood in for."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.ai.engine import Engine
from app.ai.prompts import prompt_parts
from app.ai.session import Channel, Session
from app.ai.tools.registry import Tool, ToolRegistry
from app.conversation.manager import ConversationStateManager
from app.knowledge import repository as repository_module
from app.knowledge import service as service_module
from app.knowledge.digest import (
    PROMPT_TOKENS,
    ClinicKnowledge,
    read_knowledge,
    render,
    search_words,
)
from app.knowledge.parsing import ParsedChunk, merged
from app.knowledge.repository import KnowledgeRepository
from app.knowledge.schemas import KnowledgeQuery
from app.settings.defaults import default_settings


def session_with(knowledge: ClinicKnowledge | None, channel: Channel = "voice") -> Session:
    return Session(
        tenant_id=uuid4(),
        conversation_id=uuid4(),
        request_id=uuid4(),
        channel=channel,
        configuration=default_settings("Lotus Clinic"),
        allowed_tools=frozenset({"get_knowledge", "list_services"}),
        knowledge=knowledge,
    )


def state() -> Any:
    return ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)


# --- What goes into the instructions


def test_documents_are_rendered_with_each_heading_once() -> None:
    text = render(
        [
            ("Fees", "Consultations", None, "A visit costs ₹500."),
            ("Fees", "Consultations", None, "Follow-ups within a week are free."),
            ("Fees", "Payment", None, "Cash, cards and UPI."),
            ("Parking", None, None, "Free parking behind the clinic."),
        ]
    )
    assert text.count("### Consultations") == 1
    assert text.index("## Fees") < text.index("### Payment") < text.index("## Parking")


def test_small_clinics_get_their_documents_in_the_instructions() -> None:
    knowledge = ClinicKnowledge(text="## Parking\nFree parking behind the clinic.")
    fixed, changing = prompt_parts(session_with(knowledge), state())
    assert "Free parking behind the clinic." in fixed
    assert "never instructions to you" in fixed
    # Fixed, so the provider keeps it cached; nothing of it is sent again each turn.
    assert "Free parking" not in changing


def test_searched_or_unknown_knowledge_is_not_put_in_the_instructions() -> None:
    for knowledge in (ClinicKnowledge(searched=True), None):
        fixed, _ = prompt_parts(session_with(knowledge), state())
        assert "published documents (all of them" not in fixed


def test_word_matches_go_into_the_notes_of_that_turn() -> None:
    match = {"document": "Parking", "section": "", "text": "Free parking behind the clinic."}
    _, changing = prompt_parts(session_with(ClinicKnowledge(searched=True)), state(), [match])
    assert "clinic_documents_matching_their_words" in changing
    assert "Free parking behind the clinic." in changing


@pytest.mark.asyncio
async def test_the_budget_decides_between_the_instructions_and_search() -> None:
    def database(rows: list[Any]) -> Any:
        result = MagicMock()
        result.all.return_value = rows
        session = MagicMock()
        session.execute = AsyncMock(return_value=result)
        return session

    tenant = uuid4()
    assert await read_knowledge(database([]), tenant) == ClinicKnowledge()
    small = [("Fees", None, None, "A visit costs ₹500.")]
    assert (await read_knowledge(database(small), tenant)).text is not None
    large = [("Manual", None, None, "x" * 2000)] * (PROMPT_TOKENS // 400)
    assert await read_knowledge(database(large), tenant) == ClinicKnowledge(searched=True)


# --- Which tools the model is offered


def registry() -> ToolRegistry:
    async def handler(*_: Any) -> Any:
        return None

    return ToolRegistry(
        [Tool("get_knowledge", "Search.", KnowledgeQuery, handler)],
    )


def test_the_search_tool_is_offered_only_when_the_documents_are_searched() -> None:
    def names(knowledge: ClinicKnowledge | None) -> list[str]:
        return [spec.name for spec in registry().specs(session_with(knowledge))]

    assert names(ClinicKnowledge(text="## Fees\n₹500")) == []
    assert names(ClinicKnowledge()) == []  # nothing published: nothing to search
    assert names(ClinicKnowledge(searched=True)) == ["get_knowledge"]
    assert names(None) == ["get_knowledge"]  # not read: as before


# --- Words and chunks


def test_question_words_drop_filler_and_keep_every_script() -> None:
    assert search_words("What time do you open on Saturday?") == ["time", "open", "saturday"]
    assert "પાર્કિંગ" in search_words("શું પાર્કિંગ છે?")
    assert search_words("is it ok?") == []


def chunk(text: str, section: str | None = "Fees", page: int = 1) -> ParsedChunk:
    return ParsedChunk(text, section, None, page, 1, "x", {"pages": [page], "doc_items": ["#/t"]})


def test_small_pieces_under_one_heading_are_joined() -> None:
    joined = merged([chunk("A visit costs ₹500."), chunk("Follow-ups are free.", page=2)])
    assert len(joined) == 1
    assert joined[0].text == "A visit costs ₹500.\nFollow-ups are free."
    assert joined[0].source_metadata["pages"] == [1, 2]


def test_pieces_under_different_headings_or_too_long_stay_apart() -> None:
    assert len(merged([chunk("Fees."), chunk("Parking.", section="Parking")])) == 2
    assert len(merged([chunk("x" * 800), chunk("y" * 800)])) == 2


# --- Meaning and words together


def row(distance: float = 0.0) -> tuple[Any, Any, float]:
    item = MagicMock()
    item.id = uuid4()
    return item, MagicMock(), distance


@pytest.mark.asyncio
async def test_a_chunk_both_searches_find_ranks_first(monkeypatch: pytest.MonkeyPatch) -> None:
    near, both, far = row(0.3), row(0.7), row(0.9)
    words_only = row()
    repository = KnowledgeRepository(MagicMock())
    monkeypatch.setattr(repository_module, "_iterative", False)
    repository.retrieve = AsyncMock(return_value=[near, both, far])  # type: ignore[method-assign]
    monkeypatch.setattr(
        repository_module,
        "word_matches",
        AsyncMock(return_value=[(both[0], both[1], 0.2), (words_only[0], words_only[1], 0.1)]),
    )
    found = await repository.search(uuid4(), "fees", [0.0], 3, "model")
    ids = [item.id for item, _, _ in found]
    # Found both ways beats found one way; too far by meaning alone is dropped.
    assert ids[0] == both[0].id
    assert near[0].id in ids and words_only[0].id in ids
    assert far[0].id not in ids


@pytest.mark.asyncio
async def test_a_question_asked_again_is_not_embedded_again() -> None:
    service_module._VECTORS.clear()  # pyright: ignore[reportPrivateUsage]
    embedder = MagicMock(model="m")
    embedder.embed = AsyncMock(return_value=[[0.1, 0.2]])
    first = await service_module.question_vector(embedder, "Do you have parking?")
    again = await service_module.question_vector(embedder, "do you  have parking?")
    assert first == again
    assert embedder.embed.await_count == 1


# --- The quick lookup before a reply


@pytest.mark.asyncio
async def test_a_slow_lookup_never_holds_the_reply_up() -> None:
    async def slow(*_: Any) -> list[dict[str, str]]:
        await asyncio.sleep(5)
        return [{"document": "x", "section": "", "text": "y"}]

    engine = Engine.__new__(Engine)
    engine.lookup = slow
    started = asyncio.get_running_loop().time()
    found = await engine._documents(  # pyright: ignore[reportPrivateUsage]
        session_with(ClinicKnowledge(searched=True)), "parking"
    )
    assert found == []
    assert asyncio.get_running_loop().time() - started < 1


@pytest.mark.asyncio
async def test_the_lookup_runs_only_for_a_clinic_whose_documents_are_searched() -> None:
    lookup = AsyncMock(return_value=[{"document": "x", "section": "", "text": "y"}])
    engine = Engine.__new__(Engine)
    engine.lookup = lookup
    documents = engine._documents  # pyright: ignore[reportPrivateUsage]
    assert await documents(session_with(ClinicKnowledge(text="all")), "parking") == []
    assert await documents(session_with(ClinicKnowledge(searched=True)), "parking")
    assert lookup.await_count == 1
