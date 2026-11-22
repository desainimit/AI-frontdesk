"""Knowledge found by its words as well as by its meaning, and used once read.

document_chunks.search: the chunk's words (headings and text), for word search beside
the meaning search; 'simple' keeps every language's words as written.
documents.auto_approve: the clinic chose to use the document as soon as it is read.

Revision ID: 0027_knowledge_search
Revises: 0026_call_answer_time
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027_knowledge_search"
down_revision: str | None = "0026_call_answer_time"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEARCH = (
    "to_tsvector('simple'::regconfig, coalesce(section, '') || ' ' || "
    "coalesce(subsection, '') || ' ' || text)"
)


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("auto_approve", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "document_chunks",
        sa.Column(
            "search",
            postgresql.TSVECTOR(),
            sa.Computed(SEARCH, persisted=True),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_document_chunks_search",
        "document_chunks",
        ["search"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_document_chunks_search", table_name="document_chunks")
    op.drop_column("document_chunks", "search")
    op.drop_column("documents", "auto_approve")
