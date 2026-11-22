"""Public views never contain object storage keys or raw embeddings."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Reading = Literal["reading", "ready", "failed"]


class DocumentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    source_type: str
    status: str
    active_version: int
    created_at: datetime
    # The current version: still being read, ready to use, or could not be read (why).
    reading: Reading = "reading"
    error_code: str | None = None
    # Used as soon as it is read, without approving it first.
    auto_approve: bool = False


def reading_of(version_status: str | None) -> Reading:
    if version_status == "ready":
        return "ready"
    if version_status == "failed":
        return "failed"
    return "reading"


class WrittenDocument(BaseModel):
    """A document typed in the app: questions and answers, prices, anything."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    # Markdown: "# Heading" lines start sections; blank lines separate paragraphs.
    text: str = Field(min_length=1, max_length=60_000)
    use_when_ready: bool = True


class DocumentText(BaseModel):
    name: str
    text: str


class VersionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version: int
    checksum: str
    status: str
    error_code: str | None
    created_at: datetime


class SourceView(BaseModel):
    document_id: UUID
    version: int
    document_name: str
    section: str | None
    subsection: str | None
    page_number: int | None
    text: str
    distance: float


class KnowledgeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=5, max_length=300)
    limit: int = Field(default=3, ge=1, le=5)


class KnowledgeResult(BaseModel):
    status: str
    sources: list[SourceView] = Field(default_factory=lambda: list[SourceView]())
