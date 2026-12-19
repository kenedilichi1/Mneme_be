import uuid
from datetime import datetime
from typing import List, Optional

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, String
from sqlalchemy.types import TypeDecorator
from sqlalchemy.dialects.postgresql import UUID, ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db.base_class import BaseModel
from app.modules.documents.models.document_status import DocumentStatus
from app.utils.timezone import utcnow


class _StatusType(TypeDecorator):
    """DocumentStatus in Python, plain text in the column.

    The column stays a VARCHAR guarded by ck_documents_status, so this needs
    no migration; values are converted at the boundary in both directions.
    """

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else DocumentStatus(value).value

    def process_result_value(self, value, dialect):
        return None if value is None else DocumentStatus(value)


_STATUS_VALUES = ", ".join(f"'{status}'" for status in DocumentStatus)


class Document(BaseModel):
    __tablename__ = "documents"
    __table_args__ = (
        # Membership of `status` (MNE-22); allowed *paths* live in
        # models.document_status.ALLOWED_TRANSITIONS
        CheckConstraint(f"status IN ({_STATUS_VALUES})", name="ck_documents_status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    author: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    original_filename: Mapped[str] = mapped_column(String, nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    page_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    storage_key: Mapped[str] = mapped_column(String, nullable=False)
    file_type: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[DocumentStatus] = mapped_column(
        _StatusType, nullable=False, default=DocumentStatus.PENDING_UPLOAD
    )
    tags: Mapped[List[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


    user: Mapped["User"] = relationship(back_populates="documents")
    chunks: Mapped[List["DocumentChunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )
