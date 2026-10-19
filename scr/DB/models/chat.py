"""RAG-owned chat header linked to an ERP-owned Frappe user."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Index, Integer, String, Text, text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..external_user import ERP_USER_NAME
from .base import RetiredBase, UTC_DATETIME, utc_now, utc_timestamp

if TYPE_CHECKING:
    from .messages import Message


class Chat(RetiredBase):
    """A RAG chat owned by one already-authenticated ERP user.

    Retired by ``20261002_retire_legacy_chat_projection``; kept mapped only
    because ``alembic/env.py`` imports it by name (see ``RetiredBase``).  No
    application module reads it.  Its table is deliberately outside
    ``Base.metadata`` so no ``create_all`` can recreate it.
    """

    __tablename__ = "chats"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME,
        nullable=True,
    )
    # The database stores a SHA-256 digest of a local development capability,
    # never the capability itself. Authenticated chats leave this NULL.
    dev_session_id: Mapped[str | None] = mapped_column(
        String(64).with_variant(mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(
        String(255), nullable=False, default="New Chat", server_default=text("'New Chat'")
    )
    # Existing rows are conservatively marked manual by the additive
    # migration; only chats created after that migration start at default.
    title_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="default", server_default=text("'default'")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    last_message_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    summary: Mapped[str | None] = mapped_column(Text(), nullable=True)
    summary_token_count: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    # This is deliberately not a foreign key: chats -> messages would make a
    # cyclic cascade relationship.  Repository reads validate that any stored
    # watermark still belongs to this chat before using the summary.
    summary_through_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    summary_version: Mapped[int] = mapped_column(
        Integer(), nullable=False, default=0, server_default=text("0")
    )
    summary_updated_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    total_tokens_used: Mapped[int] = mapped_column(
        Integer(), nullable=False, default=0, server_default=text("0")
    )

    messages: Mapped[list["Message"]] = relationship(
        back_populates="chat", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        Index("ix_chats_user_last_message", "user_id", last_message_at.desc(), "id"),
        Index("ix_chats_dev_session_last_message", "dev_session_id", last_message_at.desc(), "id"),
        CheckConstraint(
            "(user_id IS NOT NULL AND dev_session_id IS NULL) OR "
            "(user_id IS NULL AND dev_session_id IS NOT NULL AND LENGTH(dev_session_id) = 64)",
            name="ck_chats_exactly_one_owner",
        ).ddl_if(dialect="sqlite"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
