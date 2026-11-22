"""Upload, approve, archive, and search approved static tenant knowledge."""

import logging
from collections import OrderedDict
from hashlib import sha256
from io import BytesIO
from pathlib import PurePath
from time import monotonic
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile

from app.audit.events import AuditAction
from app.audit.service import AuditService
from app.auth.context import ActorType, RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ConflictError, NotFoundError
from app.knowledge.embeddings import Embedder
from app.knowledge.schemas import (
    DocumentText,
    DocumentView,
    KnowledgeResult,
    SourceView,
    VersionView,
    WrittenDocument,
    reading_of,
)
from app.knowledge.storage import ObjectStorage

logger = logging.getLogger(__name__)

CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "md": "text/markdown",
    "txt": "text/plain",
}
# A question asked again (the same words, the same model) is not embedded again.
_VECTORS: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_MAX_VECTORS = 512
# Whether documents made by another embedding model were looked for lately, per clinic.
_REINDEX_CHECKED: dict[tuple[UUID, str], float] = {}
REINDEX_CHECK_SECONDS = 600.0


async def question_vector(embedder: Embedder, question: str) -> list[float]:
    key = (embedder.model, " ".join(question.casefold().split()))
    cached = _VECTORS.get(key)
    if cached is not None:
        _VECTORS.move_to_end(key)
        return cached
    vector = (await embedder.embed([question], kind="query"))[0]
    _VECTORS[key] = vector
    if len(_VECTORS) > _MAX_VECTORS:
        _VECTORS.popitem(last=False)
    return vector


def reindex_due(tenant_id: UUID, model: str) -> bool:
    now = monotonic()
    if now - _REINDEX_CHECKED.get((tenant_id, model), -REINDEX_CHECK_SECONDS) < (
        REINDEX_CHECK_SECONDS
    ):
        return False
    _REINDEX_CHECKED[(tenant_id, model)] = now
    return True


def validate_upload(name: str, body: bytes, max_bytes: int) -> str:
    if not name or len(name) > 200 or any(char in name for char in "/\\\0"):
        raise ValueError("Invalid document name")
    suffix = PurePath(name).suffix.lower().lstrip(".")
    if suffix not in CONTENT_TYPES or not body or len(body) > max_bytes:
        raise ValueError("Unsupported document format or size")
    if suffix == "pdf" and not body.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF")
    if suffix in {"md", "txt"}:
        body.decode("utf-8")
    if suffix == "docx":
        try:
            with ZipFile(BytesIO(body)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError("Invalid DOCX")
                if sum(item.file_size for item in archive.infolist()) > max_bytes * 5:
                    raise ValueError("DOCX expansion limit exceeded")
        except BadZipFile:
            raise ValueError("Invalid DOCX") from None
    return suffix


class KnowledgeService:
    def __init__(
        self, uow: UnitOfWork, storage: ObjectStorage, embedder: Embedder | None = None
    ) -> None:
        self.uow, self.storage, self.embedder = uow, storage, embedder

    async def upload(
        self,
        context: RequestContext,
        name: str,
        body: bytes,
        max_bytes: int,
        document_id: UUID | None = None,
        *,
        use_when_ready: bool = False,
    ) -> DocumentView:
        require_permission(context, Permission.KNOWLEDGE_WRITE)
        source_type = validate_upload(name, body, max_bytes)
        return await self._store(
            context, name, source_type, body, document_id, use_when_ready=use_when_ready
        )

    async def write(
        self, context: RequestContext, written: WrittenDocument, document_id: UUID | None = None
    ) -> DocumentView:
        """A document typed in the app, kept and read like an uploaded Markdown file."""
        require_permission(context, Permission.KNOWLEDGE_WRITE)
        name = " ".join(written.name.split())
        if not name or any(char in name for char in "/\\\0"):
            raise ValueError("Invalid document name")
        body = written.text.replace("\r\n", "\n").strip().encode("utf-8")
        if not body:
            raise ValueError("Empty document")
        return await self._store(
            context, name, "md", body, document_id, use_when_ready=written.use_when_ready
        )

    async def text(self, context: RequestContext, document_id: UUID) -> DocumentText:
        """The text of a typed or Markdown/plain-text document, to edit it."""
        require_permission(context, Permission.KNOWLEDGE_READ)
        async with self.uow.transaction(context) as tx:
            document = await tx.knowledge.get(document_id)
            if document is None:
                raise NotFoundError()
            version = await tx.knowledge.current_version(document)
            if version is None or version.source_type not in {"md", "txt"}:
                raise ConflictError()
            key, name, checksum = version.storage_key, document.name, version.checksum
        body = await self.storage.get(key)
        if sha256(body).hexdigest() != checksum:
            raise ConflictError()
        return DocumentText(name=name, text=body.decode("utf-8"))

    async def _store(
        self,
        context: RequestContext,
        name: str,
        source_type: str,
        body: bytes,
        document_id: UUID | None,
        *,
        use_when_ready: bool,
    ) -> DocumentView:
        key = f"{context.tenant_id.hex}/{uuid4().hex}/{uuid4().hex}"
        await self.storage.put(key, body, CONTENT_TYPES[source_type])
        try:
            async with self.uow.transaction(context) as tx:
                # The repository queues the ingestion job with the new version.
                document, _ = await tx.knowledge.create_version(
                    context.tenant_id,
                    name,
                    source_type,
                    sha256(body).hexdigest(),
                    key,
                    document_id,
                    auto_approve=use_when_ready,
                )
                AuditService(tx.audit).record(
                    context, AuditAction.DOCUMENT_UPLOADED, "document", document.id
                )
                return DocumentView.model_validate(document)
        except Exception:
            await self.storage.delete(key)
            raise

    async def list_documents(
        self,
        context: RequestContext,
        limit: int,
        offset: int,
        *,
        status: str | None = None,
        q: str | None = None,
    ) -> list[DocumentView]:
        require_permission(context, Permission.KNOWLEDGE_READ)
        async with self.uow.transaction(context) as tx:
            return [
                DocumentView.model_validate(document).model_copy(
                    update={"reading": reading_of(state), "error_code": error}
                )
                for document, state, error in await tx.knowledge.list_documents(
                    limit, offset, status=status, q=q
                )
            ]

    async def versions(self, context: RequestContext, document_id: UUID) -> list[VersionView]:
        require_permission(context, Permission.KNOWLEDGE_READ)
        async with self.uow.transaction(context) as tx:
            document = await tx.knowledge.get(document_id)
            if document is None:
                raise NotFoundError()
            return [
                VersionView.model_validate(item)
                for item in await tx.knowledge.versions(document_id)
            ]

    async def set_status(
        self, context: RequestContext, document_id: UUID, *, approve: bool
    ) -> DocumentView:
        require_permission(context, Permission.KNOWLEDGE_WRITE)
        async with self.uow.transaction(context) as tx:
            document = await tx.knowledge.get_for_update(document_id)
            if document is None:
                raise NotFoundError()
            if approve:
                versions = await tx.knowledge.versions(document_id)
                if (
                    not versions
                    or versions[0].version != document.active_version
                    or versions[0].status != "ready"
                ):
                    raise ConflictError()
                document.status = "approved"
                action = AuditAction.DOCUMENT_APPROVED
            else:
                document.status = "archived"
                action = AuditAction.DOCUMENT_ARCHIVED
            AuditService(tx.audit).record(context, action, "document", document.id)
            state, error = await tx.knowledge.reading(document)
            return DocumentView.model_validate(document).model_copy(
                update={"reading": reading_of(state), "error_code": error}
            )

    async def search(
        self, context: RequestContext, question: str, limit: int = 3
    ) -> KnowledgeResult:
        if context.actor_type in {ActorType.USER, ActorType.PLATFORM_SUPPORT}:
            require_permission(context, Permission.KNOWLEDGE_READ)
        elif context.actor_type != ActorType.CALLER:
            from app.core.errors import AuthorizationError

            raise AuthorizationError()
        if not 5 <= len(question.strip()) <= 300 or not 1 <= limit <= 5:
            raise ValueError("Invalid knowledge query")
        # Check caller binding before making a paid embedding request. The second
        # transaction rechecks it after the external call, before returning data.
        async with self.uow.transaction(context):
            pass
        if self.embedder is None:
            raise RuntimeError("Knowledge embedder is unavailable")
        vector = await question_vector(self.embedder, question)
        async with self.uow.transaction(context) as tx:
            rows = await tx.knowledge.search(
                context.tenant_id, question, vector, limit, self.embedder.model
            )
            if reindex_due(context.tenant_id, self.embedder.model) and (
                await tx.knowledge.reindex_other_models(context.tenant_id, self.embedder.model)
            ):
                logger.info("knowledge_reindex_queued")
            sources = [
                SourceView(
                    document_id=document.id,
                    version=document.active_version,
                    document_name=document.name,
                    section=chunk.section,
                    subsection=chunk.subsection,
                    page_number=chunk.page_number,
                    text=chunk.text[:2200],
                    distance=distance,
                )
                for chunk, document, distance in rows
            ]
            return KnowledgeResult(status="found" if sources else "not_found", sources=sources)
