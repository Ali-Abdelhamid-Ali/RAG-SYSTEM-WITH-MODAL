"""Explicitly approved, student-scoped long-term memory facts."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CHAR, CheckConstraint, Index, Integer, String, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


# The single source of truth for "which fact rows are well-formed".
#
# MariaDB enforces this through the ``rag_memory_facts_owner_insert`` and
# ``rag_memory_facts_owner_update`` triggers installed by
# ``20260930_raven_native_refs``; those triggers are invisible to Alembic
# autogenerate and cannot be expressed as a portable constraint.  The pieces
# below are the same predicate with the triggers' ``NEW.`` prefix removed, so
# the SQLite CHECK used by the test suite rejects exactly the rows production
# rejects -- owner shape *and* provenance shape *and* approval shape, not just
# the owner columns.  ``test_user_memory_fact.py`` asserts the two stay equal.
_APPROVED_OWNER = (
    "(user_id IS NOT NULL AND approved_by_user_id IS NOT NULL "
    "AND dev_session_id IS NULL) OR "
    "(user_id IS NULL AND approved_by_user_id IS NULL "
    "AND dev_session_id IS NOT NULL AND LENGTH(dev_session_id) = 64)"
)
_APPROVED_PROVENANCE = (
    "((source_chat_id IS NOT NULL AND source_message_id IS NOT NULL) "
    "AND raven_site IS NULL AND raven_channel_id IS NULL "
    "AND raven_source_message_id IS NULL AND raven_provenance_key IS NULL) OR "
    "((source_chat_id IS NULL AND source_message_id IS NULL) "
    "AND raven_site IS NOT NULL AND raven_channel_id IS NOT NULL "
    "AND raven_source_message_id IS NOT NULL AND raven_provenance_key IS NOT NULL)"
)
_CONVERSATION_STATE = (
    "user_id IS NOT NULL AND approved_by_user_id IS NULL "
    "AND dev_session_id IS NULL AND raven_site IS NOT NULL "
    "AND raven_channel_id IS NOT NULL AND raven_provenance_key IS NOT NULL "
    "AND approved_at IS NULL AND source_chat_id IS NULL "
    "AND source_message_id IS NULL"
)
TYPED_OWNER_PREDICATE = (
    f"(record_type = 'approved_fact' AND ({_APPROVED_OWNER}) "
    f"AND ({_APPROVED_PROVENANCE}) AND approved_at IS NOT NULL) OR "
    f"(record_type = 'conversation_state' AND ({_CONVERSATION_STATE}))"
)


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
        nullable=True,
    )
    owner_identity_epoch: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    approved_by_user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME,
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
    # Only ``conversation_state`` may bind an academic course.  The binding
    # is immutable once selected; a job snapshots the per-question sources.
    rag_library_course_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rag_library_selection_version: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    # SHA-256 of the image-free immutable selection scope.  It permits a
    # channel to deliberately change materials without reusing a prior
    # course's derived summary as prompt context.
    rag_library_selection_scope_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # M13 T15 (``20261018_course_selection``): the courses the
    # student picked with chat commands plus the menu snapshot their numbers
    # refer to, as one canonical JSON document
    # (``scr.DB.schemas.course_selection.CourseSelectionState``).  Only
    # ``conversation_state`` rows carry it; NULL means nothing was chosen.
    rag_library_course_selection: Mapped[str | None] = mapped_column(Text(), nullable=True)

    __table_args__ = (
        Index("uq_user_memory_facts_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_user_memory_facts_user_approved", "user_id", "approved_at", "id"),
        Index("ix_user_memory_facts_dev_approved", "dev_session_id", "approved_at", "id"),
        Index("ix_user_memory_facts_source_message", "source_message_id"),
        Index("ix_user_memory_facts_raven_owner_channel", "user_id", "raven_site", "raven_channel_id", "id"),
        # Replaces the index MariaDB created implicitly for the dropped
        # ``tabUser`` foreign key. The identity retention sweep
        # (``scr.DB.migration.purge_retired_identity``) scans by this
        # column, so losing the index would turn it into a table scan.
        Index("ix_user_memory_facts_approved_by", "approved_by_user_id"),
        # Emitted only on SQLite: on MariaDB the identical predicate is already
        # enforced by the two row triggers, and a second, separately-worded
        # copy on the live table could silently drift from them.
        CheckConstraint(
            TYPED_OWNER_PREDICATE,
            name="ck_user_memory_facts_exactly_one_owner",
        ).ddl_if(dialect="sqlite"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
