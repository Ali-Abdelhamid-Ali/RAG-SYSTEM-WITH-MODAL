"""One mobile-assistant question (WS3, 2026-10-29).

The mobile API (``scr/integrations/assistant_mobile/``) keeps the
``eye_college`` contract's turn identity here and nothing else: who asked
(``owner_user_id``), the client's idempotency key (``request_id``, unique per
student), the LMS course and lesson the question named, the requested
``mode``, the conversation it went to (``channel_id``, ``scr/shared/
mobile_channel.py``) and the answer job (``job_id``, the deterministic id of
its ``rag_chat_jobs`` row).  The question, the answer, the state and the
citations stay in ``rag_chat_jobs`` and ``retrieval_results``; this row only
lets a turn be found by ``request_id`` and listed newest first.

``question_digest`` is the SHA-256 of the question, so a ``request_id``
replayed with another question is refused without storing the text twice.
No foreign key, like every job-ledger reference (the job may be written just
after this row; the API reconciles a row whose job is missing).
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from scr.DB.external_user import ERP_USER_NAME
from .base import UTC_DATETIME, Base, utc_now

__all__ = ["MOBILE_ASSISTANT_TURN_TABLE", "MobileAssistantTurn"]

MOBILE_ASSISTANT_TURN_TABLE = "rag_mobile_assistant_turns"


class MobileAssistantTurn(Base):
    __tablename__ = MOBILE_ASSISTANT_TURN_TABLE

    job_id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(255), nullable=False)
    course: Mapped[str] = mapped_column(String(140), nullable=False)
    lesson: Mapped[str | None] = mapped_column(String(140), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    question_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now)
    #: M1 (``20261024_mobile_conversations``): the app's UUIDv4 of the
    #: conversation; NULL is the course's default one.  ``channel_id`` is a
    #: hash over it and cannot be read back.
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    __table_args__ = (
        UniqueConstraint("owner_user_id", "request_id", name="uq_rag_mobile_turn_request"),
        Index("ix_rag_mobile_turn_owner_created", "owner_user_id", "created_at", "job_id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )
