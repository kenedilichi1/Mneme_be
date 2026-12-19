import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.documents.models.document_chunk_model import DocumentChunk
from app.modules.documents.models.document_model import Document
from app.modules.user.models.user_model import User
from app.modules.user.repositories.user_repository import UserRepository

# 768-dim unit vector along the first axis (matches _E0 planting below)
_QUERY_VECTOR = "[" + ",".join(["1.0"] + ["0.0"] * 767) + "]"


async def _explain(db: AsyncSession, sql: str, params: dict | None = None) -> str:
    result = await db.execute(text(sql), params or {})
    return "\n".join(str(row[0]) for row in result)


async def _plant_chunk(db: AsyncSession) -> DocumentChunk:
    user = await UserRepository(db).create(User(email=f"idx-{uuid.uuid4()}@ex.com"))
    doc = Document(
        user_id=user.id,
        title="indexed",
        original_filename="indexed.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key=f"{user.id}/indexed.pdf",
        status="processed",
    )
    db.add(doc)
    await db.flush()
    vector = [0.0] * 768
    vector[0] = 1.0
    chunk = DocumentChunk(
        document_id=doc.id,
        user_id=user.id,
        chunk_index=0,
        content="apple revenue growth analysis",
        token_count=6,
        embedding=vector,
    )
    db.add(chunk)
    await db.flush()
    return chunk


@pytest.mark.asyncio
async def test_hnsw_index_exists_and_serves_vector_ordering(db_session: AsyncSession):
    await _plant_chunk(db_session)
    # Empty tables make the planner prefer seq scans; force index consideration
    await db_session.execute(text("SET enable_seqscan = off"))

    plan = await _explain(
        db_session,
        """
        EXPLAIN
        SELECT id FROM document_chunks
        WHERE embedding IS NOT NULL
        ORDER BY embedding <=> CAST(:q AS vector)
        LIMIT 5
        """,
        {"q": _QUERY_VECTOR},
    )

    assert "ix_document_chunks_embedding_hnsw" in plan
    assert "Seq Scan" not in plan


@pytest.mark.asyncio
async def test_gin_index_serves_stored_tsvector_queries(db_session: AsyncSession):
    await _plant_chunk(db_session)
    await db_session.execute(text("SET enable_seqscan = off"))

    plan = await _explain(
        db_session,
        """
        EXPLAIN
        SELECT id FROM document_chunks
        WHERE content_tsv @@ to_tsquery('english', 'apple & revenue')
        """,
    )

    assert "ix_document_chunks_content_tsv" in plan
    assert "Seq Scan" not in plan


@pytest.mark.asyncio
async def test_stored_tsvector_is_generated_from_content(db_session: AsyncSession):
    chunk = await _plant_chunk(db_session)
    row = (
        await db_session.execute(
            text("SELECT content_tsv @@ to_tsquery('english', 'apple & revenue') "
                 "FROM document_chunks WHERE id = :id"),
            {"id": chunk.id},
        )
    ).scalar_one()
    assert row is True

    # Non-matching content proves the stored column tracks `content`
    row = (
        await db_session.execute(
            text("SELECT content_tsv @@ to_tsquery('english', 'zebra') "
                 "FROM document_chunks WHERE id = :id"),
            {"id": chunk.id},
        )
    ).scalar_one()
    assert row is False


# ---------------------------------------------------------------------------
# Filtered HNSW scans must not under-return
# ---------------------------------------------------------------------------


async def _plant_user_chunks(db: AsyncSession, axis: int, count: int) -> User:
    """`count` chunks for a new user, all near the unit vector on `axis`.

    Each vector gets a tiny distinct offset: pgvector folds identical vectors
    into one graph element, which would hide the under-return this guards.
    """
    user = await UserRepository(db).create(User(email=f"hnsw-{uuid.uuid4()}@ex.com"))
    doc = Document(
        user_id=user.id,
        title="t",
        original_filename="t.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key=f"{user.id}/t.pdf",
        status="processed",
    )
    db.add(doc)
    await db.flush()
    chunks = []
    for i in range(count):
        vector = [0.0] * 768
        vector[axis] = 1.0
        vector[2 + i % 700] += 0.001 * (1 + i // 700)
        chunks.append(
            DocumentChunk(
                document_id=doc.id,
                user_id=user.id,
                chunk_index=i,
                content=f"chunk {i}",
                token_count=2,
                embedding=vector,
            )
        )
    db.add_all(chunks)
    await db.flush()
    return user


async def test_filtered_hnsw_scan_returns_the_users_own_chunks(db_session: AsyncSession):
    """Library search filters by user_id. When the planner serves it from the
    HNSW index (large tables), the index yields the globally nearest
    `hnsw.ef_search` (40) candidates and the filter runs afterwards. Without
    iterative scanning, a user whose chunks are all farther from the query
    than another user's gets zero results.

    pgvector >= 1.0 defaults `hnsw.iterative_scan` to strict_order, which keeps
    scanning until LIMIT rows pass the filter. This pins that behaviour: it
    fails on a server where iterative scan is off (pgvector < 1.0 default).
    """
    from app.modules.documents.repositories.document_chunk_repository import (
        DocumentChunkRepository,
    )

    target = await _plant_user_chunks(db_session, axis=1, count=300)
    await _plant_user_chunks(db_session, axis=0, count=300)  # nearer the query

    # Reproduce the large-table plan: HNSW is then the only path that yields
    # rows ordered by distance.
    for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
        await db_session.execute(text(f"SET LOCAL {setting} = off"))
    plan = await _explain(
        db_session,
        "EXPLAIN SELECT id FROM document_chunks WHERE user_id = :user_id "
        "ORDER BY embedding <=> CAST(:q AS vector) LIMIT 5",
        {"user_id": target.id, "q": _QUERY_VECTOR},
    )
    assert "ix_document_chunks_embedding_hnsw" in plan

    query = [0.0] * 768
    query[0] = 1.0
    results = await DocumentChunkRepository(db_session).vector_search(
        query, target.id, limit=5
    )

    assert len(results) == 5
    assert all(chunk.user_id == target.id for chunk, _ in results)
