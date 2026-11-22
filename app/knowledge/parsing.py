"""Docling structure is preserved through chunks and page provenance."""

import re
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import cast

# Chunks are sized by characters, so no model-specific tokenizer is needed. The limit
# is about 1,000 English tokens and stays well inside the embedding model's input.
MAX_CHUNK_CHARACTERS = 4000
# Small pieces under the same heading (a list, short paragraphs) are joined up to about
# this size, so a search finds the whole answer rather than one line of it.
MERGE_CHARACTERS = 1200


def approximate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


@dataclass(frozen=True)
class ParsedChunk:
    text: str
    section: str | None
    subsection: str | None
    page_number: int | None
    token_count: int
    checksum: str
    source_metadata: dict[str, object]


def merged(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    """Neighbouring chunks under the same heading, joined while they stay small."""
    out: list[ParsedChunk] = []
    for chunk in chunks:
        last = out[-1] if out else None
        if (
            last is not None
            and (last.section, last.subsection) == (chunk.section, chunk.subsection)
            and len(last.text) + 1 + len(chunk.text) <= MERGE_CHARACTERS
        ):
            text = f"{last.text}\n{chunk.text}"
            pages = sorted({*_pages(last), *_pages(chunk)})
            references = [*_references(last), *_references(chunk)][:20]
            out[-1] = ParsedChunk(
                text,
                last.section,
                last.subsection,
                last.page_number if last.page_number is not None else chunk.page_number,
                approximate_tokens(text),
                sha256(text.encode()).hexdigest(),
                {"pages": pages[:20], "doc_items": references},
            )
            continue
        out.append(chunk)
    return out


def _pages(chunk: ParsedChunk) -> list[int]:
    pages: object = chunk.source_metadata.get("pages")
    if not isinstance(pages, list):
        return []
    return [page for page in cast(list[object], pages) if isinstance(page, int)]


def _references(chunk: ParsedChunk) -> list[str]:
    items: object = chunk.source_metadata.get("doc_items")
    if not isinstance(items, list):
        return []
    return [str(item) for item in cast(list[object], items)]


def parse_document(name: str, body: bytes, kind: str | None = None) -> list[ParsedChunk]:
    """`kind` is the stored source type; a file's own extension when not given. Plain
    text is read as Markdown: paragraphs stay paragraphs, "#" lines become headings."""
    # Docling is an optional worker dependency; importing it never slows API startup.
    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter
    from docling_core.transforms.chunker.doc_chunk import DocChunk
    from docling_core.transforms.chunker.hierarchical_chunker import HierarchicalChunker

    extension = (kind or name.rsplit(".", 1)[-1]).lower()
    allowed = {
        "pdf": InputFormat.PDF,
        "docx": InputFormat.DOCX,
        "md": InputFormat.MD,
        "txt": InputFormat.MD,
    }
    if extension not in allowed:
        raise ValueError("Unsupported document format")
    converter = DocumentConverter(allowed_formats=[allowed[extension]])
    # The converter reads the format from the name too.
    suffix = "md" if extension == "txt" else extension
    document = converter.convert(
        DocumentStream(name=f"document.{suffix}", stream=BytesIO(body)),
        max_file_size=25_000_000,
        max_num_pages=100,
    ).document
    chunks: list[ParsedChunk] = []
    for raw in HierarchicalChunker().chunk(dl_doc=document):
        if not isinstance(raw, DocChunk):
            continue
        headings = raw.meta.headings or []
        section = str(headings[0])[:300] if headings else None
        subsection = str(headings[-1])[:300] if len(headings) > 1 else None
        pages = sorted({prov.page_no for item in raw.meta.doc_items for prov in item.prov})
        page_number = pages[0] if pages else None
        references = [str(item.self_ref) for item in raw.meta.doc_items][:20]
        # Split only exceptional oversized semantic elements at sentence boundaries.
        paragraphs = re.split(r"(?<=[.!?।])\s+|\n\n+", raw.text.strip())
        current = ""
        for paragraph in [*paragraphs, ""]:
            proposed = f"{current} {paragraph}".strip()
            if paragraph and len(proposed) <= MAX_CHUNK_CHARACTERS:
                current = proposed
                continue
            if current:
                chunks.append(
                    ParsedChunk(
                        current,
                        section,
                        subsection,
                        page_number,
                        approximate_tokens(current),
                        sha256(current.encode()).hexdigest(),
                        {"pages": pages[:20], "doc_items": references},
                    )
                )
            current = paragraph
            if len(current) > MAX_CHUNK_CHARACTERS:
                # An indivisible element is rejected instead of embedding an
                # overlong input or silently discarding source provenance.
                raise ValueError("Document contains an oversized element")
    chunks = merged(chunks)
    if not chunks or len(chunks) > 1000:
        raise ValueError("Document has no usable content or too many chunks")
    return chunks
