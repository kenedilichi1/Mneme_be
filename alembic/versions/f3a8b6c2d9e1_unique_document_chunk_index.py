"""unique (document_id, chunk_index) on document_chunks

Two workers could process the same document concurrently and insert every
chunk twice. The worker now claims documents atomically; this constraint makes
any future duplicate insert fail loudly instead of silently doubling search
results.

Existing duplicates are removed first, keeping the newest row per
(document_id, chunk_index). Concurrent runs parse the same file, so the copies
are equivalent.

Revision ID: f3a8b6c2d9e1
Revises: e7c4a9f2b3d1
Create Date: 2026-12-18 19:30:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f3a8b6c2d9e1"
down_revision: Union[str, Sequence[str], None] = "e7c4a9f2b3d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM document_chunks
        WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY document_id, chunk_index
                    ORDER BY created_at DESC, id DESC
                ) AS rn
                FROM document_chunks
            ) ranked
            WHERE rn > 1
        )
        """
    )
    op.create_unique_constraint(
        "uq_document_chunks_document_id_chunk_index",
        "document_chunks",
        ["document_id", "chunk_index"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_document_chunks_document_id_chunk_index",
        "document_chunks",
        type_="unique",
    )
