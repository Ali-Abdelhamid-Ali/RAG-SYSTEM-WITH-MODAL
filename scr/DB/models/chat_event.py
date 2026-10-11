"""Minimal, server-timestamped UI activity events for later aggregation."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class ChatEvent(Base):
    """An idempotent event from an already-authorized UI session.

    The event has no user, device, IP, client timestamp, or duration column.
    Engagement is derived only from server-observed open, focus, blur, and close events.
    """

    __tablename__ = "chat_events"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    # Historical projection locator only.  Native rows leave it NULL and the
    # legacy table is retired by the guarded cutover migration.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    raven_owner_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, nullable=True)
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    ui_session_id: Mapped[UUID] = mapped_column(nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Calculated by the repository from server UTC time in fixed 15-second
    # windows, so repeated client submissions collapse without a process-local
    # cache or a heartbeat row for every browser tick.
    #
    # Which unique key actually bounds them depends on the row's provenance.
    # ``uq_chat_events_session_type_bucket`` below is keyed on ``chat_id``,
    # which is NULL for every native row, and MariaDB treats NULLs in a unique
    # index as distinct -- so that constraint is inert for native rows and only
    # ever bounded the retired legacy projection.  The native window is
    # enforced instead by ``uq_chat_events_raven_provenance_key``: the
    # repository derives that key from
    # ``(owner, site, channel, ui_session_id, event_type, bucket)``, which is a
    # strictly narrower window than the legacy key because it is also per
    # owner and per channel.  See ``NativeConversationActivityRepository.record_event``
    # (``scr/DB/crud/conversation_activity.py``).
    bucket_started_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )

    __table_args__ = (
        Index("uq_chat_events_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_chat_events_chat_received", "chat_id", "received_at", "id"),
        Index("ix_chat_events_raven_owner_received", "raven_owner_user_id", "received_at", "id"),
        Index("ix_chat_events_raven_channel_received", "raven_site", "raven_channel_id", "received_at", "id"),
        Index("ix_chat_events_chat_bucket", "chat_id", "bucket_started_at", "id"),
        Index("ix_chat_events_type_received", "event_type", "received_at", "id"),
        Index("ix_chat_events_session_received", "ui_session_id", "received_at", "id"),
        # Retained, not relied upon: it bounded the retired legacy projection
        # and is inert for native rows (NULL ``chat_id``).  Dropping it would
        # be a schema change with no benefit for the rows that exist today.
        UniqueConstraint(
            "chat_id", "ui_session_id", "event_type", "bucket_started_at",
            name="uq_chat_events_session_type_bucket",
        ),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
