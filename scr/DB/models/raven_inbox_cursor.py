"""The Raven inbox poller's durable cursor and lease (WS2, 2026-10-29).

One row per inbox consumer.  ``cursor_modified`` / ``cursor_message_id`` are
the ``(modified, name)`` of the last ``Raven Message`` the poller handled, in
UTC; ``lease_owner`` / ``lease_expires_at`` let exactly one poller process
advance it at a time. Namespaced scan consumers retain channel continuations;
reply consumers reserve a unique reply_key and retain the Raven Message.name
in cursor_message_id. It holds no student text and no identity: the site is
the deployment's Raven site, the message id an opaque Frappe name.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import UTC_DATETIME, Base, utc_now

__all__ = ["RAVEN_INBOX_CURSOR_TABLE", "RavenInboxCursor"]

RAVEN_INBOX_CURSOR_TABLE = "rag_raven_inbox_cursors"


class RavenInboxCursor(Base):
    __tablename__ = RAVEN_INBOX_CURSOR_TABLE

    consumer: Mapped[str] = mapped_column(String(64), primary_key=True)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    cursor_modified: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False)
    cursor_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now)
    # Namespaced consumers also hold channel continuation and reply reservations.
    # A delivery consumer uses cursor_message_id for the committed Raven name.
    scan_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    reply_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reply_channel_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    delivery_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delivery_final_started: Mapped[bool | None] = mapped_column(Boolean(), nullable=True)

    __table_args__ = (
        UniqueConstraint("reply_key", name="uq_rag_raven_reply_key"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )
