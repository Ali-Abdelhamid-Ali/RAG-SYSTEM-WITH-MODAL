"""The Raven inbox poller's durable cursor and lease (WS2, 2026-10-29).

One row per inbox consumer.  ``cursor_modified`` / ``cursor_message_id`` are
the ``(modified, name)`` of the last ``Raven Message`` the poller handled, in
UTC; ``lease_owner`` / ``lease_expires_at`` let exactly one poller process
advance it at a time.  It holds no student text and no identity: the site is
the deployment's Raven site, the message id an opaque Frappe name.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import String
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

    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
