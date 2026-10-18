"""Durable, fenced work ledger for Raven-to-RAG chat processing.

This is operational state, not an analytics table.  It preserves a verified
Raven request long enough for short-lived workers to hand it off safely.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, BigInteger, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.mysql import VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from scr.DB.external_user import ERP_USER_NAME

from .base import UTC_DATETIME, Base, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER


class RagChatJob(Base):
    """One deterministic answer, title, or summary work item.

    ``chat_id`` and ``reply_message_id`` deliberately have no foreign keys:
    answer acceptance happens before the dispatcher creates the derived chat
    and reply rows.  Reconciliation validates their ownership before use.
    """

    __tablename__ = "rag_chat_jobs"

    # Raven derives this before acceptance from its durable source namespace.
    # The database validates it as a UUID but never invents another ID space.
    id: Mapped[UUID] = mapped_column(primary_key=True)
    job_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(
        ERP_USER_NAME,
        nullable=False,
    )
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(255), nullable=False)
    question_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # Bridge-owned edit revision for native sources.  Legacy and pre-revision
    # jobs remain zero, preserving their existing deterministic identifiers.
    source_revision: Mapped[int] = mapped_column(
        BigInteger(), nullable=False, default=0, server_default=text("0")
    )
    question: Mapped[str | None] = mapped_column(Text(), nullable=True)
    # Exact SHA-256 of the validated UTF-8 question.  Callbacks use this to
    # reject edited/deleted Raven source messages without copying them again.
    question_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Server-established observability context for a native handoff.  These
    # stay nullable for legacy rows and are never sourced from browser or
    # Raven payload identifiers.  ``traceparent`` retains the accepted span
    # parent so a restarted worker can create a correctly linked attempt.
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    traceparent: Mapped[str | None] = mapped_column(String(55), nullable=True)
    # A server-authorized library selection is copied immutably at native
    # answer acceptance.  Null preserves historical no-retrieval jobs.
    rag_library_selection_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    rag_library_selection_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rag_library_selection_version: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    # The IDs are deterministic source bindings, so accepting the job does
    # not need to create a chat or answer while the Raven handoff is waiting.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    reply_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    answer_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    raven_reply_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    # Native reaction source cursor survives clear/removal of message_feedback.
    native_feedback_source_revision: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    native_feedback_source_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Native-only jobs cannot rely on a projected assistant Message for durable
    # callback retries. The content is written once under the job lease fence.
    answer_content: Mapped[str | None] = mapped_column(Text(), nullable=True)
    answer_content_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ``no_context`` is a durable model-free answer outcome.  Null preserves
    # historic rows; provider-generated answers record ``model`` on write.
    answer_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Canonical, server-derived terminal answer quality metadata. It holds no
    # source text/IDs, prompt, user content, or browser value; detailed source
    # provenance remains in retrieval_results.
    answer_decision_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    # A summary request is coalesced per chat.  Calls received while its job
    # is pending or running increment this generation so a completion can
    # requeue once for the newer transcript instead of losing that intent.
    summary_coalesce_version: Mapped[int] = mapped_column(
        Integer(), nullable=False, default=0, server_default=text("0")
    )
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(Integer(), nullable=False, default=0, server_default=text("0"))
    # ``attempts`` includes both generation and delivery leases.  Keep a
    # separate pre-dispatch budget so a callback retry can never consume the
    # no-provider-send generation allowance.
    pre_dispatch_retry_count: Mapped[int] = mapped_column(
        Integer(), nullable=False, default=0, server_default=text("0")
    )
    # Set only when a worker first claims generation work.  Accepted work
    # that has never been claimed must not expire merely while queued.
    first_pre_dispatch_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    lease_fence: Mapped[int] = mapped_column(Integer(), nullable=False, default=0, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    generation_started_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    available_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    accepted_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=utc_timestamp(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    failure_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # v2 records reuse the existing ledger for jobs, inbox acks and stream
    # leadership/sequence allocation. Legacy fields remain for rollback only.
    record_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    v2_site: Mapped[str | None] = mapped_column(String(255).with_variant(VARCHAR(255, charset="ascii", collation="ascii_bin"), "mysql", "mariadb"))
    v2_owner: Mapped[str | None] = mapped_column(String(128).with_variant(VARCHAR(128, charset="ascii", collation="ascii_bin"), "mysql", "mariadb"))
    v2_channel: Mapped[str | None] = mapped_column(String(128).with_variant(VARCHAR(128, charset="ascii", collation="ascii_bin"), "mysql", "mariadb"))
    wire_job_id: Mapped[str | None] = mapped_column(String(128).with_variant(VARCHAR(128, charset="ascii", collation="ascii_bin"), "mysql", "mariadb"))
    purpose: Mapped[str | None] = mapped_column(String(24))
    event_id: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    payload_digest: Mapped[str | None] = mapped_column(String(64))
    ack_json: Mapped[dict | None] = mapped_column(JSON)
    envelope_json: Mapped[dict | None] = mapped_column(JSON)
    stream_sequence: Mapped[int | None] = mapped_column(BigInteger)
    stream_generation: Mapped[str | None] = mapped_column(String(64))
    deadline_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    expires_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)

    __table_args__ = (
        UniqueConstraint("v2_site", "wire_job_id", "source_revision", "v2_owner", "v2_channel", name="uq_v2_job_binding"),
        UniqueConstraint("v2_site", "wire_job_id", name="uq_v2_wire_job"),
        UniqueConstraint("v2_site", "purpose", "idempotency_key", name="uq_v2_event_key"),
        UniqueConstraint("v2_site", "purpose", "event_id", name="uq_v2_event_id"),
        Index("ix_v2_job_retention", "expires_at"),
        Index("ix_rag_chat_jobs_claim_generation", "state", "available_at", "accepted_at", "id"),
        Index("ix_rag_chat_jobs_claim_delivery", "state", "lease_expires_at", "accepted_at", "id"),
        Index(
            "ix_rag_chat_jobs_channel_order",
            "owner_user_id",
            "site",
            "channel_id",
            "state",
            "accepted_at",
            "id",
        ),
        Index("ix_rag_chat_jobs_owner_accepted", "owner_user_id", "accepted_at", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
