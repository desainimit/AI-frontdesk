"""Tenant document API: raw request bodies with strict size and format checks."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request

from app.api.tenancy import Context, Cursor, DatabaseDependency, Limit, Search
from app.core.database.pages import Page, decode_cursor, page
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import ConflictError
from app.core.settings import Settings
from app.knowledge.embeddings import MeteredEmbedder, open_embedder
from app.knowledge.schemas import (
    DocumentText,
    DocumentView,
    KnowledgeQuery,
    KnowledgeResult,
    VersionView,
    WrittenDocument,
)
from app.knowledge.service import KnowledgeService
from app.knowledge.storage import build_storage
from app.voice.usage import record_usage

router = APIRouter(prefix="/api/v1/knowledge", tags=["knowledge"])

MAX_UPLOAD_BYTES = 10_000_000
FileName = Annotated[str, Header(alias="X-File-Name", min_length=1, max_length=200)]
# Use the document as soon as it is read, without approving it first.
UseWhenReady = Annotated[bool, Query(alias="use_when_ready")]


def service(request: Request, database: DatabaseDependency) -> KnowledgeService:
    settings: Settings = request.app.state.settings
    return KnowledgeService(UnitOfWork(database.session_factory), build_storage(settings))


async def body(request: Request) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Document is too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/documents", status_code=202)
async def upload_document(
    request: Request,
    name: FileName,
    context: Context,
    database: DatabaseDependency,
    use_when_ready: UseWhenReady = False,
) -> DocumentView:
    try:
        return await service(request, database).upload(
            context, name, await body(request), MAX_UPLOAD_BYTES, use_when_ready=use_when_ready
        )
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid document") from None


@router.post("/documents/text", status_code=202)
async def write_document(
    written: WrittenDocument, request: Request, context: Context, database: DatabaseDependency
) -> DocumentView:
    """A document typed in the app. It is read like an uploaded Markdown file."""
    try:
        return await service(request, database).write(context, written)
    except ValueError:
        raise HTTPException(422, "Invalid document") from None


@router.put("/documents/{document_id}/text", status_code=202)
async def rewrite_document(
    document_id: UUID,
    written: WrittenDocument,
    request: Request,
    context: Context,
    database: DatabaseDependency,
) -> DocumentView:
    """A new version of a typed (or Markdown) document, from its edited text."""
    try:
        return await service(request, database).write(context, written, document_id)
    except ValueError:
        raise HTTPException(422, "Invalid document") from None


@router.get("/documents/{document_id}/text")
async def document_text(
    document_id: UUID, request: Request, context: Context, database: DatabaseDependency
) -> DocumentText:
    try:
        return await service(request, database).text(context, document_id)
    except (ConflictError, UnicodeError):
        raise HTTPException(409, "This document is not text") from None


@router.post("/documents/{document_id}/versions", status_code=202)
async def upload_version(
    document_id: UUID,
    request: Request,
    name: FileName,
    context: Context,
    database: DatabaseDependency,
    use_when_ready: UseWhenReady = False,
) -> DocumentView:
    try:
        return await service(request, database).upload(
            context,
            name,
            await body(request),
            MAX_UPLOAD_BYTES,
            document_id,
            use_when_ready=use_when_ready,
        )
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid document") from None


@router.get("/documents")
async def list_documents(
    request: Request,
    context: Context,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    status: Literal["draft", "approved", "archived"] | None = None,
    q: Search = None,
) -> Page[DocumentView]:
    # Listing existing records needs no embedding provider or ingestion worker.
    offset = decode_cursor(cursor)
    rows = await service(request, database).list_documents(
        context, limit + 1, offset, status=status, q=q
    )
    return page(rows, limit, offset)


@router.get("/documents/{document_id}/versions")
async def list_versions(
    document_id: UUID, request: Request, context: Context, database: DatabaseDependency
) -> list[VersionView]:
    return await service(request, database).versions(context, document_id)


@router.post("/documents/{document_id}/approve")
async def approve_document(
    document_id: UUID, request: Request, context: Context, database: DatabaseDependency
) -> DocumentView:
    return await service(request, database).set_status(context, document_id, approve=True)


@router.post("/documents/{document_id}/archive")
async def archive_document(
    document_id: UUID, request: Request, context: Context, database: DatabaseDependency
) -> DocumentView:
    return await service(request, database).set_status(context, document_id, approve=False)


@router.post("/search")
async def search_knowledge(
    query: KnowledgeQuery, request: Request, context: Context, database: DatabaseDependency
) -> KnowledgeResult:
    settings: Settings = request.app.state.settings
    provider = await open_embedder(
        settings, getattr(request.app.state, "integration_resolver", None), context.tenant_id
    )
    try:
        return await KnowledgeService(
            UnitOfWork(database.session_factory),
            build_storage(request.app.state.settings),
            provider,
        ).search(context, query.question, query.limit)
    finally:
        if isinstance(provider, MeteredEmbedder):
            await record_usage(
                database.session_factory, context.tenant_id, provider.rows(context.tenant_id)
            )
        await provider.close()
