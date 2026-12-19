import asyncio
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.queue.events import DocumentEvent, DocumentEventType
from app.modules.documents.models.document_chunk_model import DocumentChunk
from app.modules.documents.models.document_model import Document
from app.modules.documents.services.docling_parser import ParsedChunk, ParsedDocument
from app.modules.user.models.user_model import User
from app.worker import document_worker
from app.worker.document_worker import (
    MAX_ATTEMPTS,
    handle_message,
    process_document,
)


@pytest.mark.asyncio
async def test_process_document_success():
    doc_id = uuid.uuid4()
    user_id = uuid.uuid4()

    event = DocumentEvent(
        event_type=DocumentEventType.DOCUMENT_UPLOADED,
        document_id=str(doc_id),
        user_id=str(user_id),
        storage_key=f"{user_id}/{doc_id}.pdf",
    )

    mock_doc = Document(
        id=doc_id,
        user_id=user_id,
        title="Sample Book",
        author="Author",
        original_filename="sample.pdf",
        file_size=1024,
        file_type="application/pdf",
        storage_key=f"{user_id}/db-key.pdf",
        status="processing",  # as returned by the claim
    )

    mock_parsed_doc = ParsedDocument(
        title="Parsed Title",
        author="Author",
        page_count=5,
        file_type="application/pdf",
        text_content="Sample text content",
        chunks=[
            ParsedChunk(
                chunk_index=0,
                content="Chunk 1 text",
                page_number=1,
                section_title="Chapter 1",
                token_count=10,
            ),
            ParsedChunk(
                chunk_index=1,
                content="Chunk 2 text",
                page_number=2,
                section_title="Chapter 2",
                token_count=10,
            ),
        ],
    )

    mock_embeddings = [[0.1] * 768, [0.2] * 768]

    mock_session = AsyncMock()

    mock_doc_repo = AsyncMock()
    mock_doc_repo.claim_for_processing.return_value = mock_doc
    mock_doc_repo.update.return_value = mock_doc

    mock_chunk_repo = AsyncMock()
    mock_chunk_repo.create_many.return_value = []

    with patch(
        "app.worker.document_worker.AsyncSessionLocal",
        return_value=mock_session,
    ), patch(
        "app.worker.document_worker.DocumentRepository",
        return_value=mock_doc_repo,
    ), patch(
        "app.worker.document_worker.DocumentChunkRepository",
        return_value=mock_chunk_repo,
    ), patch(
        "app.worker.document_worker.storage_service.download_file_to_path"
    ) as mock_download, patch(
        "app.worker.document_worker.docling_parser.parse_document",
        return_value=mock_parsed_doc,
    ), patch(
        "app.worker.document_worker.embedding_service.generate_embeddings",
        new_callable=AsyncMock,
        return_value=mock_embeddings,
    ) as mock_gen_embeds:
        await process_document(event)

        mock_doc_repo.claim_for_processing.assert_called_once_with(doc_id, user_id)
        mock_download.assert_called_once()
        assert mock_download.call_args[0][0] == f"{user_id}/db-key.pdf"
        mock_gen_embeds.assert_called_once_with(["Chunk 1 text", "Chunk 2 text"])
        mock_chunk_repo.create_many.assert_called_once()

        created_chunks = mock_chunk_repo.create_many.call_args[0][0]
        assert len(created_chunks) == 2
        assert created_chunks[0].content == "Chunk 1 text"
        assert created_chunks[0].embedding == [0.1] * 768
        assert created_chunks[1].content == "Chunk 2 text"
        assert created_chunks[1].embedding == [0.2] * 768

        assert mock_doc.status == "processed"
        assert mock_doc.page_count == 5


def make_event() -> DocumentEvent:
    user_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    return DocumentEvent(
        event_type=DocumentEventType.DOCUMENT_UPLOADED,
        document_id=str(doc_id),
        user_id=str(user_id),
        storage_key=f"{user_id}/{doc_id}.pdf",
    )


def make_message(event: DocumentEvent | None, attempt: int | None = None, redelivered=False):
    import json

    message = MagicMock()
    message.body = (
        json.dumps(event.to_dict()).encode() if event else b"not json"
    )
    message.headers = {"x-attempt": attempt} if attempt else {}
    message.content_type = "application/json"
    message.redelivered = redelivered
    message.ack = AsyncMock()
    return message


@pytest.fixture
def broker():
    """Captures (routing_key, headers) of everything the worker publishes."""
    published: list[tuple[str, dict]] = []

    async def publish(msg, routing_key):
        published.append((routing_key, msg.headers))

    channel = MagicMock()
    channel.default_exchange.publish = AsyncMock(side_effect=publish)
    with patch.object(document_worker.rabbitmq, "channel", channel):
        yield published


@pytest.fixture
def statuses():
    recorded: list[str] = []

    async def fake_set_status(event, status):
        recorded.append(status)

    with patch.object(document_worker, "set_document_status", side_effect=fake_set_status):
        yield recorded


async def test_success_acks(broker, statuses):
    message = make_message(make_event())
    with patch.object(document_worker, "process_document", new_callable=AsyncMock):
        await handle_message(message)
    message.ack.assert_awaited_once()
    assert broker == []


async def test_transient_error_schedules_retry(broker, statuses):
    message = make_message(make_event())
    with patch.object(
        document_worker, "process_document", AsyncMock(side_effect=ConnectionError("db down"))
    ):
        await handle_message(message)

    assert broker[0][0].endswith(".retry.1")
    assert broker[0][1]["x-attempt"] == 2
    assert statuses == ["uploaded"]
    message.ack.assert_awaited_once()


async def test_retry_attempt_uses_next_delay_queue(broker, statuses):
    message = make_message(make_event(), attempt=2)
    with patch.object(
        document_worker, "process_document", AsyncMock(side_effect=TimeoutError())
    ):
        await handle_message(message)
    assert broker[0][0].endswith(".retry.2")
    assert broker[0][1]["x-attempt"] == 3


async def test_last_attempt_dead_letters_and_fails(broker, statuses):
    message = make_message(make_event(), attempt=MAX_ATTEMPTS)
    with patch.object(
        document_worker, "process_document", AsyncMock(side_effect=ConnectionError("still down"))
    ):
        await handle_message(message)

    assert broker[0][0].endswith(".dead")
    assert "still down" in broker[0][1]["x-failure-reason"]
    assert statuses == ["failed"]
    message.ack.assert_awaited_once()


async def test_permanent_error_fails_without_retry(broker, statuses):
    from app.modules.documents.services.docling_parser import UnsupportedDocumentTypeError

    message = make_message(make_event())
    with patch.object(
        document_worker,
        "process_document",
        AsyncMock(side_effect=UnsupportedDocumentTypeError("bad")),
    ):
        await handle_message(message)

    assert broker == []
    assert statuses == ["failed"]
    message.ack.assert_awaited_once()


async def test_missing_file_in_storage_is_permanent(broker, statuses):
    from botocore.exceptions import ClientError

    error = ClientError({"Error": {"Code": "404"}}, "GetObject")
    message = make_message(make_event())
    with patch.object(document_worker, "process_document", AsyncMock(side_effect=error)):
        await handle_message(message)
    assert broker == []
    assert statuses == ["failed"]


async def test_oversized_file_in_storage_is_permanent(broker, statuses):
    from app.core.storage.b2_storage import FileTooLargeError

    message = make_message(make_event())
    with patch.object(
        document_worker,
        "process_document",
        AsyncMock(side_effect=FileTooLargeError("too big")),
    ):
        await handle_message(message)
    assert broker == []
    assert statuses == ["failed"]
    message.ack.assert_awaited_once()


async def test_redelivery_counts_as_attempt_without_reprocessing(broker, statuses):
    message = make_message(make_event(), redelivered=True)
    process = AsyncMock()
    with patch.object(document_worker, "process_document", process):
        await handle_message(message)

    process.assert_not_called()
    assert broker[0][0].endswith(".retry.1")
    message.ack.assert_awaited_once()


async def test_crash_loop_is_capped(broker, statuses):
    message = make_message(make_event(), attempt=MAX_ATTEMPTS, redelivered=True)
    with patch.object(document_worker, "process_document", AsyncMock()):
        await handle_message(message)
    assert broker[0][0].endswith(".dead")
    assert statuses == ["failed"]


async def test_malformed_message_is_dead_lettered(broker, statuses):
    message = make_message(None)
    await handle_message(message)
    assert broker[0][0].endswith(".dead")
    assert statuses == []
    message.ack.assert_awaited_once()


async def test_db_error_rolls_back_and_propagates():
    event = make_event()
    doc = Document(
        id=uuid.UUID(event.document_id),
        user_id=uuid.UUID(event.user_id),
        title="t",
        original_filename="a.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key=event.storage_key,
        status="processing",
    )
    parsed = ParsedDocument(
        file_type="application/pdf",
        text_content="x",
        chunks=[ParsedChunk(chunk_index=0, content="x", token_count=1)],
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.claim_for_processing.return_value = doc
    chunk_repo = AsyncMock()
    chunk_repo.create_many.side_effect = RuntimeError("flush failed")

    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ), patch.object(
        document_worker, "DocumentChunkRepository", return_value=chunk_repo
    ), patch.object(
        document_worker.storage_service, "download_file_to_path"
    ), patch.object(
        document_worker.docling_parser, "parse_document", return_value=parsed
    ), patch.object(
        document_worker.embedding_service,
        "generate_embeddings",
        AsyncMock(return_value=[[0.1] * 768]),
    ):
        with pytest.raises(RuntimeError):
            await process_document(event)

    session.rollback.assert_awaited_once()


@pytest.mark.parametrize("status", ["processed", "processing", None])
async def test_unclaimable_document_is_skipped(status):
    """Not 'uploaded' (already done, another worker has it, or the row is
    gone): the claim returns None and the pipeline never starts."""
    event = make_event()
    doc = MagicMock(status=status) if status else None
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.claim_for_processing.return_value = None
    doc_repo.get_by_id.return_value = doc
    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ), patch.object(document_worker.storage_service, "download_file_to_path") as download:
        await process_document(event)
    download.assert_not_called()
    doc_repo.update.assert_not_awaited()


async def test_document_deleted_mid_processing_stops_cleanly(broker, statuses):
    message = make_message(make_event())
    with patch.object(
        document_worker,
        "process_document",
        AsyncMock(side_effect=document_worker.DocumentDeletedError("row gone")),
    ):
        await handle_message(message)

    # Ack without retry or dead-letter, and without touching a status that
    # no longer exists (MNE-21)
    message.ack.assert_awaited_once()
    assert broker == []
    assert statuses == []


def _integrity_error(sqlstate: str):
    from sqlalchemy.exc import IntegrityError

    orig = Exception("constraint violated")
    orig.sqlstate = sqlstate
    return IntegrityError("INSERT INTO document_chunks ...", {}, orig)


async def _process_with_chunk_insert_error(error):
    event = make_event()
    doc = Document(
        id=uuid.UUID(event.document_id),
        user_id=uuid.UUID(event.user_id),
        title="t",
        original_filename="a.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key=event.storage_key,
        status="processing",
    )
    parsed = ParsedDocument(
        file_type="application/pdf",
        text_content="x",
        chunks=[ParsedChunk(chunk_index=0, content="x", token_count=1)],
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.claim_for_processing.return_value = doc
    chunk_repo = AsyncMock()
    chunk_repo.create_many.side_effect = error

    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ), patch.object(
        document_worker, "DocumentChunkRepository", return_value=chunk_repo
    ), patch.object(
        document_worker.storage_service, "download_file_to_path"
    ), patch.object(
        document_worker.docling_parser, "parse_document", return_value=parsed
    ), patch.object(
        document_worker.embedding_service,
        "generate_embeddings",
        AsyncMock(return_value=[[0.1] * 768]),
    ):
        await process_document(event)


async def test_foreign_key_violation_means_document_was_deleted():
    with pytest.raises(document_worker.DocumentDeletedError):
        await _process_with_chunk_insert_error(_integrity_error("23503"))


async def test_unique_violation_is_retried_not_treated_as_deleted():
    """A duplicate chunk is not a deletion: acking it as one would leave the
    document stuck in 'processing'. It must reach the retry path instead."""
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        await _process_with_chunk_insert_error(_integrity_error("23505"))


async def test_set_status_leaves_processed_document_alone():
    """A stale outcome for a document that already finished must not regress it."""
    event = make_event()
    doc = MagicMock(status="processed")
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.get_by_id.return_value = doc
    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ):
        await document_worker.set_document_status(event, "failed")
        await document_worker.set_document_status(event, "uploaded")

    assert doc.status == "processed"
    doc_repo.update.assert_not_awaited()


async def test_set_status_swallows_illegal_transition():
    """An impossible outcome must not escape: the caller acks right after."""
    event = make_event()
    doc = MagicMock(status="pending_upload")
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.get_by_id.return_value = doc
    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ):
        await document_worker.set_document_status(event, "processed")

    assert doc.status == "pending_upload"
    doc_repo.update.assert_not_awaited()


async def test_stale_message_for_finished_document_does_not_loop(broker):
    """Regression: last-attempt outcome on an already-processed document used to
    raise before the ack, so the message was requeued forever and a copy was
    dead-lettered on every pass."""
    event = make_event()
    message = make_message(event, attempt=MAX_ATTEMPTS)
    doc = MagicMock(status="processed")
    session = AsyncMock()
    session.__aenter__.return_value = session
    doc_repo = AsyncMock()
    doc_repo.get_by_id.return_value = doc

    with patch.object(document_worker, "AsyncSessionLocal", return_value=session), patch.object(
        document_worker, "DocumentRepository", return_value=doc_repo
    ), patch.object(
        document_worker, "process_document", AsyncMock(side_effect=ConnectionError("down"))
    ):
        await handle_message(message)

    message.ack.assert_awaited_once()
    assert doc.status == "processed"
    dead = [rk for rk, _ in broker if rk.endswith(".dead")]
    assert dead == [document_worker.dead_letter_queue_name(document_worker.QUEUE_NAME)]


async def test_concurrent_deliveries_process_a_document_once(test_engine):
    """Two copies of the same event (a retried confirm, a re-embed requeue)
    picked up by two workers at once must not both run the pipeline: the
    second would re-insert every chunk and double the document's search hits.
    """
    factory = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    async with factory() as session:
        user = User(email=f"claim-{uuid.uuid4()}@example.com")
        session.add(user)
        await session.flush()
        doc = Document(
            user_id=user.id,
            title="t",
            original_filename="a.pdf",
            file_size=1,
            file_type="application/pdf",
            storage_key="k",
            status="uploaded",
        )
        session.add(doc)
        await session.commit()

    event = DocumentEvent(
        event_type=DocumentEventType.DOCUMENT_UPLOADED,
        document_id=str(doc.id),
        user_id=str(user.id),
        storage_key="k",
    )
    parsed = ParsedDocument(
        file_type="application/pdf",
        text_content="x",
        chunks=[
            ParsedChunk(chunk_index=0, content="a", token_count=1),
            ParsedChunk(chunk_index=1, content="b", token_count=1),
        ],
    )

    def slow_parse(*_args):
        time.sleep(0.3)  # keep both deliveries in flight at the same time
        return parsed

    try:
        with patch.object(document_worker, "AsyncSessionLocal", factory), patch.object(
            document_worker.storage_service, "download_file_to_path"
        ) as download, patch.object(
            document_worker.docling_parser, "parse_document", side_effect=slow_parse
        ), patch.object(
            document_worker.embedding_service,
            "generate_embeddings",
            AsyncMock(return_value=[[0.1] * 768, [0.2] * 768]),
        ):
            await asyncio.gather(process_document(event), process_document(event))

        async with factory() as session:
            chunk_count = (
                await session.execute(
                    select(func.count()).where(DocumentChunk.document_id == doc.id)
                )
            ).scalar_one()
            status = (
                await session.execute(select(Document.status).where(Document.id == doc.id))
            ).scalar_one()

        assert download.call_count == 1
        assert chunk_count == 2
        assert status == "processed"
    finally:
        async with factory() as session:
            await session.execute(delete(User).where(User.id == user.id))
            await session.commit()
