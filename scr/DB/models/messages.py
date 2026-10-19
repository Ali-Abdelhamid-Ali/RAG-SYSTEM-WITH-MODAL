"""Message model kept deliberately independent of unknown ERP enum values."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import RetiredBase, UTC_DATETIME, utc_now, utc_timestamp


class Message(RetiredBase):
    """Retired with ``chats``; see ``scr.DB.models.base.RetiredBase``."""

    __tablename__ = "messages"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    # Allowed application roles are documented by the repository contract:
    # user, assistant, system, tool.  There is intentionally no DB enum/check.
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text(), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    # Message-level counts are legacy completion-only metadata.  They are
    # nullable because a provider often does not report a completion count.
    # Request totals were on ``model_runs`` until M8.2 (2026-10-12); they are
    # now traced to LangSmith only.
    token_count: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    response_time_ms: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    model_used: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", server_default=text("''")
    )
    error_flag: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, default=False, server_default=text("0")
    )
    # Feedback vocabulary is ERP/product-owned and has not been supplied.
    feedback: Mapped[str | None] = mapped_column(String(64), nullable=True)

    chat: Mapped["Chat"] = relationship(back_populates="messages")

    __table_args__ = (
        Index("ix_messages_chat_timestamp", "chat_id", "timestamp", "id"),
        Index("ix_messages_chat_role_timestamp", "chat_id", "role", "timestamp", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
