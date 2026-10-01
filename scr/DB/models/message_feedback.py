"""Authoritative structured feedback for an assistant message."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME, external_user_name
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class MessageFeedback(Base):
    """One mutable student rating/detail record for one assistant reply."""

    __tablename__ = "message_feedback"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Nullable historical locators; the native provenance tuple is the active
    # authority after legacy projections are retired.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    message_id: Mapped[UUID | None] = mapped_column(nullable=True, unique=True)
    raven_owner_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, ForeignKey(external_user_name, ondelete="CASCADE", onupdate="CASCADE"), nullable=True)
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    feedback: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text(), nullable=True)
    suggested_answer: Mapped[str | None] = mapped_column(Text(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, onupdate=utc_now, server_default=utc_timestamp()
    )

    __table_args__ = (
        Index("uq_message_feedback_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_message_feedback_chat_updated", "chat_id", "updated_at", "id"),
        Index("ix_message_feedback_raven_owner_updated", "raven_owner_user_id", "updated_at", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
