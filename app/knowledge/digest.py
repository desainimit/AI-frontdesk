"""The clinic's published knowledge, as a conversation is given it.

Most clinics publish a few pages: hours, fees, policies, a FAQ. Those are put whole into
the fixed part of the instructions, which the model provider keeps cached, so the
receptionist answers from them at once, in the caller's language, without a search
that would cost the caller a second model round trip. Only a clinic whose documents do
not fit is searched; there a quick word match runs before each reply, and the model can
still search by meaning.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Float, Text, cast, func, literal, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database.rls import set_tenant_scope
from app.knowledge.models import Document, DocumentChunk, DocumentVersion
from app.knowledge.parsing import approximate_tokens

logger = logging.getLogger(__name__)

# About three pages of text. Kept in the provider's cache, it costs a fraction of
# what a search round trip costs in time, and less than one in tokens.
PROMPT_TOKENS = 3000
# Read at most this much to decide; a clinic with more is searched.
_READ_CHARACTERS = PROMPT_TOKENS * 4 + 4000
# Words that say nothing about what is asked; matching them would match everything.
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "could",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "please",
        "so",
        "that",
        "the",
        "their",
        "them",
        "there",
        "they",
        "this",
        "to",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yes",
        "hi",
        "hello",
        "ok",
        "okay",
        "tell",
        "want",
        "know",
        "about",
        "any",
        "much",
        "many",
        "there",
        "also",
        "just",
        "like",
        "need",
        "get",
    ]
)
# Letters, and the vowel signs and other marks of Indian scripts (Devanagari to
# Malayalam), which Python does not count as word characters: without them
# "પાર્કિંગ" would split into single consonants.
_WORD = re.compile(r"(?:[^\W_]|[\u0900-\u0d7f])+", re.UNICODE)


@dataclass(frozen=True)
class ClinicKnowledge:
    # Everything the clinic published, when it fits the instructions; otherwise None.
    text: str | None = None
    # Published knowledge too long for the instructions: it is searched instead.
    searched: bool = False

    @property
    def any(self) -> bool:
        return self.text is not None or self.searched


NONE = ClinicKnowledge()


def _live(tenant_id: UUID) -> list[Any]:
    """Chunks of approved documents' current, fully read versions."""
    return [
        DocumentChunk.tenant_id == tenant_id,
        Document.tenant_id == tenant_id,
        Document.status == "approved",
        DocumentVersion.status == "ready",
        Document.active_version == DocumentVersion.version,
    ]


def _joined(query: Any) -> Any:
    return query.join(
        Document,
        (Document.tenant_id == DocumentChunk.tenant_id)
        & (Document.id == DocumentChunk.document_id),
    ).join(
        DocumentVersion,
        (DocumentVersion.tenant_id == DocumentChunk.tenant_id)
        & (DocumentVersion.id == DocumentChunk.document_version_id),
    )


def render(rows: list[tuple[str, str | None, str | None, str]]) -> str:
    """Documents as short headed sections: "## name", then each heading once."""
    out: list[str] = []
    document = heading = None
    for name, section, subsection, text in rows:
        if name != document:
            document, heading = name, None
            out.append(f"## {name}")
        title = " / ".join(part for part in (section, subsection) if part)
        if title and title != heading:
            heading = title
            out.append(f"### {title}")
        out.append(text.strip())
    return "\n".join(out)


async def read_knowledge(session: AsyncSession, tenant_id: UUID) -> ClinicKnowledge:
    rows = (
        await session.execute(
            _joined(
                select(
                    Document.name,
                    DocumentChunk.section,
                    DocumentChunk.subsection,
                    func.left(DocumentChunk.text, _READ_CHARACTERS),
                )
            )
            .where(*_live(tenant_id))
            .order_by(Document.name, Document.id, DocumentChunk.ordinal)
            # One chunk more than fits at the smallest size is enough to know.
            .limit(PROMPT_TOKENS // 10 + 1)
        )
    ).all()
    if not rows:
        return NONE
    if len(rows) > PROMPT_TOKENS // 10:
        return ClinicKnowledge(searched=True)
    # Measured as it is sent: each document's name and each heading appear once.
    text = render([(name, section, subsection, body) for name, section, subsection, body in rows])
    if approximate_tokens(text) > PROMPT_TOKENS:
        return ClinicKnowledge(searched=True)
    return ClinicKnowledge(text=text)


async def clinic_knowledge(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID
) -> ClinicKnowledge:
    """What a new conversation is given. Never fails it: without its knowledge, the
    receptionist can still search (or take a message), as before."""
    try:
        async with sessions.begin() as session:
            await set_tenant_scope(session, tenant_id)
            return await read_knowledge(session, tenant_id)
    except Exception as error:
        logger.warning(
            "clinic_knowledge_unavailable",
            extra={"tenant_id": str(tenant_id), "error_type": type(error).__name__},
        )
        return ClinicKnowledge(searched=True)


def search_words(text: str, limit: int = 12) -> list[str]:
    """The words of a question worth matching, lowercased, at most `limit` of them."""
    seen: dict[str, None] = {}
    for word in _WORD.findall(text.casefold()):
        if (len(word) > 2 or not word.isascii()) and word not in STOPWORDS:
            seen.setdefault(word, None)
    return list(seen)[:limit]


def word_query(words: list[str]) -> Any:
    """Any of the words: a question rarely shares all its words with the answer."""
    # The words hold only letters, digits and marks (search_words), never query syntax.
    return func.to_tsquery(
        literal_column("'simple'::regconfig"),
        literal(" | ".join(words), type_=Text),
    )


async def word_matches(
    session: AsyncSession, tenant_id: UUID, question: str, limit: int
) -> list[tuple[DocumentChunk, Document, float]]:
    """Chunks sharing the question's words, best first, with how well they match
    (ts_rank_cd normalised by length: 0 is nothing, higher is better)."""
    words = search_words(question)
    if not words:
        return []
    query = word_query(words)
    rank = cast(func.ts_rank_cd(DocumentChunk.search, query, 32), Float())
    rows = await session.execute(
        _joined(select(DocumentChunk, Document, rank))
        .where(*_live(tenant_id), DocumentChunk.search.op("@@")(query))
        .order_by(rank.desc())
        .limit(limit)
    )
    return [(chunk, document, float(score)) for chunk, document, score in rows.all()]


# A word match this good, on the caller's own words, is worth putting in front of the
# model before it replies; weaker ones it can search for itself.
STRONG_MATCH = 0.05


async def quick_lookup(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, words: str, limit: int = 2
) -> list[dict[str, str]]:
    """Clinic documents that share the caller's words, for a clinic whose documents are
    searched: a database query only (no model, no cost), so it runs before each reply.
    Empty when nothing matches well or the database is slow."""
    if not search_words(words):
        return []
    try:
        async with sessions.begin() as session:
            await set_tenant_scope(session, tenant_id)
            rows = await word_matches(session, tenant_id, words, limit)
    except Exception as error:
        logger.warning("knowledge_lookup_failed", extra={"error_type": type(error).__name__})
        return []
    return [
        {
            "document": document.name,
            "section": " / ".join(filter(None, (chunk.section, chunk.subsection))),
            "text": chunk.text[:1200],
        }
        for chunk, document, score in rows
        if score >= STRONG_MATCH
    ]
