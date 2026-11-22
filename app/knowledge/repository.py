"""Tenant-scoped knowledge writes and source-aware retrieval: by meaning and by words."""

import logging
from uuid import UUID, uuid4

from sqlalchemy import exists, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.search import contains
from app.knowledge.digest import word_matches
from app.knowledge.models import Document, DocumentChunk, DocumentVersion, KnowledgeJob

logger = logging.getLogger(__name__)

# Candidates each way before they are merged: more than are returned, so a chunk that
# both searches rank fairly well beats one only a single search ranks first.
CANDIDATES = 20
# Reciprocal rank fusion's usual constant.
_RRF = 60
# A meaning match no further than this is kept on its own; further ones only when the
# question's words are in it too.
CLOSE = 0.6
RELATED = 0.75
# Whether this database's pgvector lets a filtered index search keep looking (0.8+).
_iterative: bool | None = None


class KnowledgeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_version(
        self,
        tenant_id: UUID,
        name: str,
        source_type: str,
        checksum: str,
        storage_key: str,
        document_id: UUID | None = None,
        auto_approve: bool = False,
    ) -> tuple[Document, DocumentVersion]:
        if document_id is None:
            document = Document(
                id=uuid4(),
                tenant_id=tenant_id,
                name=name,
                source_type=source_type,
                status="draft",
                active_version=1,
                auto_approve=auto_approve,
            )
            self.session.add(document)
        else:
            document = await self.session.scalar(
                select(Document).where(Document.id == document_id).with_for_update()
            )
            if document is None or document.status == "archived":
                from app.core.errors import NotFoundError

                raise NotFoundError()
            document.active_version += 1
            document.name = name
            document.source_type = source_type
            document.status = "draft"
            document.auto_approve = auto_approve
        version = DocumentVersion(
            id=uuid4(),
            tenant_id=tenant_id,
            document_id=document.id,
            version=document.active_version,
            checksum=checksum,
            name=name,
            source_type=source_type,
            storage_key=storage_key,
            status="pending",
            attempts=0,
        )
        self.session.add(version)
        self.session.add(
            KnowledgeJob(
                id=uuid4(),
                tenant_id=tenant_id,
                document_version_id=version.id,
                status="pending",
                attempts=0,
            )
        )
        await self.session.flush()
        return document, version

    async def reading(self, document: Document) -> tuple[str | None, str | None]:
        """The current version's status and error code."""
        row = (
            await self.session.execute(
                select(DocumentVersion.status, DocumentVersion.error_code).where(
                    DocumentVersion.tenant_id == document.tenant_id,
                    DocumentVersion.document_id == document.id,
                    DocumentVersion.version == document.active_version,
                )
            )
        ).first()
        return (row[0], row[1]) if row is not None else (None, None)

    async def current_version(self, document: Document) -> DocumentVersion | None:
        return await self.session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.tenant_id == document.tenant_id,
                DocumentVersion.document_id == document.id,
                DocumentVersion.version == document.active_version,
            )
        )

    async def list_documents(
        self, limit: int, offset: int, *, status: str | None = None, q: str | None = None
    ) -> list[tuple[Document, str | None, str | None]]:
        query = select(Document, DocumentVersion.status, DocumentVersion.error_code).outerjoin(
            DocumentVersion,
            (DocumentVersion.tenant_id == Document.tenant_id)
            & (DocumentVersion.document_id == Document.id)
            & (DocumentVersion.version == Document.active_version),
        )
        if status is not None:
            query = query.where(Document.status == status)
        search = contains(q, Document.name)
        if search is not None:
            query = query.where(search)
        rows = await self.session.execute(
            query.order_by(Document.created_at.desc(), Document.id).limit(limit).offset(offset)
        )
        return [(document, state, error) for document, state, error in rows.tuples()]

    async def get(self, document_id: UUID) -> Document | None:
        return await self.session.get(Document, document_id)

    async def get_for_update(self, document_id: UUID) -> Document | None:
        return await self.session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )

    async def versions(self, document_id: UUID) -> list[DocumentVersion]:
        return list(
            (
                await self.session.scalars(
                    select(DocumentVersion)
                    .where(DocumentVersion.document_id == document_id)
                    .order_by(DocumentVersion.version.desc())
                    .limit(50)
                )
            ).all()
        )

    async def _keep_looking(self) -> None:
        """The vector index finds the nearest chunks of every clinic first and filters to
        this clinic after; with many clinics it could find none of this one's. pgvector
        0.8+ keeps looking until enough of this clinic's are found."""
        global _iterative
        if _iterative is False:
            return
        try:
            async with self.session.begin_nested():
                await self.session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            _iterative = True
        except DBAPIError:
            _iterative = False
            logger.warning("knowledge_iterative_scan_unavailable")

    async def search(
        self, tenant_id: UUID, question: str, vector: list[float], limit: int, model: str
    ) -> list[tuple[DocumentChunk, Document, float]]:
        """The best chunks for a question, by meaning and by its words together.

        Each chunk gets 1/(60 + rank) from each search that found it, the usual fusion.
        A chunk only the meaning search found is kept when it is close; one both found
        may be further. The distance returned is the meaning search's (1.0 when only the
        words matched)."""
        await self._keep_looking()
        meaning = await self.retrieve(tenant_id, vector, CANDIDATES, model)
        words = await word_matches(self.session, tenant_id, question, CANDIDATES)
        scores: dict[UUID, float] = {}
        found: dict[UUID, tuple[DocumentChunk, Document, float]] = {}
        worded = {chunk.id for chunk, _, _ in words}
        for rank, (chunk, document, distance) in enumerate(meaning):
            if distance <= CLOSE or (chunk.id in worded and distance <= RELATED):
                scores[chunk.id] = scores.get(chunk.id, 0.0) + 1 / (_RRF + rank)
                found[chunk.id] = (chunk, document, distance)
        for rank, (chunk, document, _) in enumerate(words):
            scores[chunk.id] = scores.get(chunk.id, 0.0) + 1 / (_RRF + rank)
            found.setdefault(chunk.id, (chunk, document, 1.0))
        best = sorted(scores, key=lambda chunk_id: scores[chunk_id], reverse=True)
        return [found[chunk_id] for chunk_id in best[:limit]]

    async def retrieve(
        self, tenant_id: UUID, vector: list[float], limit: int, model: str
    ) -> list[tuple[DocumentChunk, Document, float]]:
        distance = DocumentChunk.embedding.cosine_distance(vector)
        rows = await self.session.execute(
            select(DocumentChunk, Document, distance)
            .join(
                Document,
                (Document.tenant_id == DocumentChunk.tenant_id)
                & (Document.id == DocumentChunk.document_id),
            )
            .join(
                DocumentVersion,
                (DocumentVersion.tenant_id == DocumentChunk.tenant_id)
                & (DocumentVersion.id == DocumentChunk.document_version_id),
            )
            .where(
                DocumentChunk.tenant_id == tenant_id,
                Document.tenant_id == tenant_id,
                Document.status == "approved",
                DocumentVersion.status == "ready",
                Document.active_version == DocumentVersion.version,
                # Only vectors from the model that made the question's vector compare.
                # Chunks from before the model was recorded count as matching.
                DocumentChunk.embedding_model.in_((model, "")),
            )
            .order_by(distance)
            .limit(limit)
        )
        found = [(chunk, document, float(score)) for chunk, document, score in rows.all()]
        # The relaxed index search may return them a little out of order.
        return sorted(found, key=lambda row: row[2])

    async def reindex_other_models(self, tenant_id: UUID, model: str) -> int:
        """Queue every live document whose chunks another model made, once, so it is
        searchable again after the embedding model changed. Returns how many."""
        stale = (
            await self.session.scalars(
                select(DocumentVersion.id)
                .join(
                    Document,
                    (Document.tenant_id == DocumentVersion.tenant_id)
                    & (Document.id == DocumentVersion.document_id)
                    & (Document.active_version == DocumentVersion.version),
                )
                .where(
                    DocumentVersion.tenant_id == tenant_id,
                    DocumentVersion.status == "ready",
                    exists().where(
                        DocumentChunk.tenant_id == tenant_id,
                        DocumentChunk.document_version_id == DocumentVersion.id,
                        DocumentChunk.embedding_model.not_in((model, "")),
                    ),
                    ~exists().where(
                        KnowledgeJob.tenant_id == tenant_id,
                        KnowledgeJob.document_version_id == DocumentVersion.id,
                        KnowledgeJob.status.in_(("pending", "processing")),
                    ),
                )
                .limit(50)
            )
        ).all()
        for version_id in stale:
            self.session.add(
                KnowledgeJob(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    document_version_id=version_id,
                    status="pending",
                    attempts=0,
                )
            )
        await self.session.flush()
        return len(stale)
