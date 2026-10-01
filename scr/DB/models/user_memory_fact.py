"""Explicitly approved, student-scoped long-term memory facts."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME, external_user_name
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class UserMemoryFact(Base):
    """A non-sensitive fact explicitly approved by the owning student.

    The database relationships make a chat or source-message deletion erase
    facts derived from it.  No model-generated fact is stored through this
    entity; callers must present the approved text and provenance.
    """

    __tablename__ = "user_memory_facts"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # An approved fact belongs either to an ERP student or a local cookie
    # session.  The XOR constraint below prevents mixed or ownerless rows.
    user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME,
        ForeignKey(external_user_name, ondelete="CASCADE", onupdate="CASCADE"),
        nullable=True,
    )
    approved_by_user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME,
        ForeignKey(external_user_name, ondelete="CASCADE", onupdate="CASCADE"),
        nullable=True,
    )
    dev_session_id: Mapped[str | None] = mapped_column(
        String(64).with_variant(mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb"),
        nullable=True,
    )
    # Historical locators remain nullable metadata. Native Raven records carry
    # complete textual provenance and never invent projection UUIDs.
    source_chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    source_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    record_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="approved_fact", server_default="approved_fact"
    )
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_source_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="preference")
    content: Mapped[str | None] = mapped_column(Text(), nullable=True)
    # Explicitly set by approved-fact writers. Conversation-state rows must
    # remain NULL; a Python/server default would fabricate an approval.
    approved_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    # Only ``conversation_state`` uses this group. Source title is a snapshot
    # for CAS/change detection; Raven stays authoritative where it has a true
    # display title. AI-thread display state remains assistant-owned.
    display_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text(), nullable=True)
    summary_version: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    summary_token_count: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    summary_watermark_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    state_updated_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)

    __table_args__ = (
        Index("uq_user_memory_facts_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_user_memory_facts_user_approved", "user_id", "approved_at", "id"),
        Index("ix_user_memory_facts_dev_approved", "dev_session_id", "approved_at", "id"),
        Index("ix_user_memory_facts_source_message", "source_message_id"),
        Index("ix_user_memory_facts_raven_owner_channel", "user_id", "raven_site", "raven_channel_id", "id"),
        CheckConstraint(
            "(record_type = 'conversation_state' AND user_id IS NOT NULL "
            "AND approved_by_user_id IS NULL AND dev_session_id IS NULL) OR "
            "(record_type = 'approved_fact' AND ((user_id IS NOT NULL "
            "AND approved_by_user_id IS NOT NULL AND dev_session_id IS NULL) OR "
            "(user_id IS NULL AND approved_by_user_id IS NULL AND dev_session_id IS NOT NULL "
            "AND LENGTH(dev_session_id) = 64)))",
            name="ck_user_memory_facts_exactly_one_owner",
        ).ddl_if(dialect="sqlite"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
