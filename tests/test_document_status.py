import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, StatementError

from app.modules.documents.models.document_model import Document
from app.modules.documents.models.document_status import (
    ALLOWED_TRANSITIONS,
    DocumentStatus,
    InvalidStatusTransition,
    transition,
)
from app.modules.user.models.user_model import User
from app.modules.user.repositories.user_repository import UserRepository


def make_document(status: str) -> Document:
    return Document(
        user_id=uuid.uuid4(),
        title="doc",
        original_filename="doc.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key="k",
        status=status,
    )


def test_enum_covers_every_status():
    assert {s.value for s in DocumentStatus} == {
        "pending_upload",
        "uploaded",
        "processing",
        "processed",
        "failed",
    }
    # Every status has a transition entry (and no unknown keys)
    assert set(ALLOWED_TRANSITIONS) == set(DocumentStatus)


@pytest.mark.parametrize(
    "source, target",
    [
        ("pending_upload", "uploaded"),
        ("pending_upload", "failed"),
        ("uploaded", "processing"),
        ("processing", "processed"),
        ("processing", "uploaded"),
        ("processing", "failed"),
        ("processed", "uploaded"),
        ("failed", "uploaded"),
    ],
)
def test_allowed_transitions(source, target):
    doc = make_document(source)
    transition(doc, DocumentStatus(target))
    assert doc.status == target


@pytest.mark.parametrize(
    "source, target",
    [
        ("processed", "processing"),
        ("processed", "failed"),
        ("pending_upload", "processing"),
        ("pending_upload", "processed"),
        ("uploaded", "failed"),
        ("failed", "processed"),
        ("failed", "processing"),
    ],
)
def test_forbidden_transitions_raise(source, target):
    doc = make_document(source)
    with pytest.raises(InvalidStatusTransition):
        transition(doc, DocumentStatus(target))
    assert doc.status == source  # unchanged


def test_self_transition_is_noop():
    doc = make_document("processing")
    transition(doc, DocumentStatus.PROCESSING)
    assert doc.status == DocumentStatus.PROCESSING


@pytest.mark.asyncio
async def test_db_check_constraint_rejects_unknown_status(db_session):
    """The database guards the column even for writes that bypass the ORM."""
    user = await UserRepository(db_session).create(User(email="status-check@example.com"))
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO documents (id, user_id, title, original_filename,
                    file_size, storage_key, file_type, status, created_at)
                VALUES (:id, :user_id, 'bogus', 'bogus.pdf', 1, 'k',
                    'application/pdf', 'not_a_status', now())
                """
            ),
            {"id": uuid.uuid4(), "user_id": user.id},
        )
    await db_session.rollback()


@pytest.mark.asyncio
async def test_orm_rejects_unknown_status_before_the_database(db_session):
    user = await UserRepository(db_session).create(User(email="status-orm@example.com"))
    db_session.add(
        Document(
            user_id=user.id,
            title="bogus",
            original_filename="bogus.pdf",
            file_size=1,
            file_type="application/pdf",
            storage_key="k",
            status="not_a_status",
        )
    )
    with pytest.raises(StatementError, match="not_a_status"):
        await db_session.flush()
    await db_session.rollback()


@pytest.mark.asyncio
async def test_status_round_trips_as_enum(db_session):
    user = await UserRepository(db_session).create(User(email="status-enum@example.com"))
    doc = Document(
        user_id=user.id,
        title="t",
        original_filename="t.pdf",
        file_size=1,
        file_type="application/pdf",
        storage_key="k",
    )
    db_session.add(doc)
    await db_session.flush()
    await db_session.refresh(doc)  # reload from the row, through the column type

    assert doc.status is DocumentStatus.PENDING_UPLOAD
    stored = (
        await db_session.execute(text("SELECT status FROM documents WHERE id = :id"), {"id": doc.id})
    ).scalar_one()
    assert stored == "pending_upload" and type(stored) is str
