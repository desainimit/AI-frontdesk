"""How well clinic knowledge is found: questions a patient asks, in English, Hindi and
Gujarati, against the Sunrise Clinic sample documents (sample-knowledge/sunrise-clinic).

    EVAL_PROVIDER=openrouter EVAL_API_KEY=... \
    KNOWLEDGE_CLINIC="Sunrise Clinic" python -m tests.evals.knowledge

It reads the clinic's chunks from the database in MIGRATION_DATABASE_URL (the host
`host.docker.internal` is read as 127.0.0.1) and changes nothing there. Each question is
embedded once with the provider's embedding model, so a run is billed: about 40 short
texts, well under a cent, printed at the end. The same documents must have been read
with that provider's model (the clinic's own or the platform's).

For each question it reports whether the expected document is among the top three, by
meaning alone, by words alone, and by both together (what the receptionist uses), and
whether the clinic fits in the instructions without a search at all.
"""

import asyncio
import os
import re
import sys
from dataclasses import dataclass

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database.rls import set_tenant_scope
from app.core.settings import Settings
from app.knowledge.digest import read_knowledge, word_matches
from app.knowledge.embeddings import build_embedder
from app.knowledge.models import DocumentChunk
from app.knowledge.repository import KnowledgeRepository
from app.tenants.models import Tenant


@dataclass(frozen=True)
class Question:
    text: str
    # A word of the expected document's name ("fees" for 03-services-and-fees.pdf).
    document: str
    language: str


QUESTIONS = [
    Question("Is there parking near the clinic?", "overview", "en"),
    Question("What is your address?", "overview", "en"),
    Question("Which bus stop is nearest?", "overview", "en"),
    Question("Is the clinic open on Sunday?", "faq", "en"),
    Question("Are you closed on Diwali?", "overview", "en"),
    Question("When does the lab open for fasting blood tests?", "overview", "en"),
    Question("Which days does the gynaecologist see patients?", "doctors", "en"),
    Question("Is the child specialist available in the morning?", "faq", "en"),
    Question("How much does a consultation cost?", "fees", "en"),
    Question("What does a root canal cost?", "fees", "en"),
    Question("Do you accept health insurance?", "fees", "en"),
    Question("Can I pay by UPI?", "fees", "en"),
    Question("Can I cancel my appointment without paying?", "policies", "en"),
    Question("Do you give prescriptions over the phone?", "policies", "en"),
    Question("How early should a new patient arrive?", "policies", "en"),
    Question("Do you do home visits?", "faq", "en"),
    Question("Can I get a medical certificate?", "faq", "en"),
    Question("क्या क्लिनिक के पास पार्किंग है?", "overview", "hi"),
    Question("रविवार को क्लिनिक खुला है?", "faq", "hi"),
    Question("डॉक्टर की फीस कितनी है?", "fees", "hi"),
    Question("क्या आप बीमा लेते हैं?", "fees", "hi"),
    Question("अपॉइंटमेंट कैसे कैंसल करें?", "policies", "hi"),
    Question("क्या लेडी डॉक्टर मिल सकती है?", "faq", "hi"),
    Question("बच्चों के डॉक्टर कब बैठते हैं?", "doctors", "hi"),
    Question("Kya clinic Sunday ko khula hai?", "faq", "hi-Latn"),
    Question("Consultation ki fees kitni hai?", "fees", "hi-Latn"),
    Question("ક્લિનિક પાસે પાર્કિંગ છે?", "overview", "gu"),
    Question("રવિવારે ક્લિનિક ખુલ્લું છે?", "faq", "gu"),
    Question("ડૉક્ટરની ફી કેટલી છે?", "fees", "gu"),
    Question("શું તમે વીમો સ્વીકારો છો?", "fees", "gu"),
    Question("એપોઇન્ટમેન્ટ કેન્સલ કરવા શું કરવું?", "policies", "gu"),
    Question("દાંતના ડૉક્ટર ક્યારે મળે?", "doctors", "gu"),
    Question("બ્લડ ટેસ્ટ પહેલાં શું કરવું?", "faq", "gu"),
]


def hit(names: list[str], expected: str) -> bool:
    return any(expected in name.casefold() for name in names[:3])


def local(url: str) -> str:
    return re.sub(r"@host\.docker\.internal([:/])", r"@127.0.0.1\1", url)


async def main() -> int:
    provider = os.environ.get("EVAL_PROVIDER", "openrouter")
    key = os.environ.get("EVAL_API_KEY", "")
    clinic = os.environ.get("KNOWLEDGE_CLINIC", "Sunrise Clinic")
    if not key:
        print("Set EVAL_API_KEY (and EVAL_PROVIDER: openrouter or gemini).", file=sys.stderr)
        return 2
    settings = Settings.from_environment()
    engine = create_async_engine(local(settings.migration_url), poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    embedder = build_embedder(provider, SecretStr(key))
    sent = 0
    totals = {"meaning": 0, "words": 0, "both": 0}
    by_language: dict[str, list[bool]] = {}
    try:
        async with sessions.begin() as session:
            # Several clinics may share a name; the one with documents is meant.
            tenant = await session.scalar(
                select(DocumentChunk.tenant_id)
                .join(Tenant, Tenant.id == DocumentChunk.tenant_id)
                .where(Tenant.name == clinic)
                .limit(1)
            )
            if tenant is None:
                print(f"No clinic named {clinic!r}.", file=sys.stderr)
                return 2
            await set_tenant_scope(session, tenant)
            knowledge = await read_knowledge(session, tenant)
            fits = knowledge.text is not None
            size = len(knowledge.text or "") // 4
            print(
                f"In the instructions without a search: {'yes' if fits else 'no'}"
                + (f" (about {size} tokens)" if fits else "")
            )
            repository = KnowledgeRepository(session)
            print(f"\n{'meaning':>7} {'words':>5} {'both':>4}  question")
            for question in QUESTIONS:
                vector = (await embedder.embed([question.text], kind="query"))[0]
                sent += len(question.text)
                meaning = await repository.retrieve(tenant, vector, 3, embedder.model)
                words = await word_matches(session, tenant, question.text, 3)
                both = await repository.search(tenant, question.text, vector, 3, embedder.model)
                marks = {
                    "meaning": hit(
                        [d.name for _, d, distance in meaning if distance <= 0.6], question.document
                    ),
                    "words": hit([d.name for _, d, _ in words], question.document),
                    "both": hit([d.name for _, d, _ in both], question.document),
                }
                for name, ok in marks.items():
                    totals[name] += ok
                by_language.setdefault(question.language, []).append(marks["both"])
                row = " ".join(
                    f"{'yes' if marks[n] else ' - ':>{w}}"
                    for n, w in (("meaning", 7), ("words", 5), ("both", 4))
                )
                print(f"{row}  [{question.language}] {question.text}")
    finally:
        close = getattr(embedder, "close", None)
        if close is not None:
            await close()
        await engine.dispose()
    count = len(QUESTIONS)
    print(
        f"\nFound in the top three: meaning {totals['meaning']}/{count}, "
        f"words {totals['words']}/{count}, both {totals['both']}/{count}"
    )
    for language, marks in by_language.items():
        print(f"  {language}: {sum(marks)}/{len(marks)}")
    # text-embedding-3-small is $0.02 per million tokens; about four characters a token.
    print(f"Embedded about {sent // 4} tokens (about ${sent / 4 * 0.02 / 1_000_000:.6f}).")
    return 0 if totals["both"] >= count * 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
