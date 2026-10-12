"""Prompt-selected retrieval candidates recorded for a trusted chat context."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class RetrievalResult(Base):
    """One selected retrieval candidate, without copying its source content."""

    __tablename__ = "retrieval_results"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    # Kept only for historical readability; no foreign key may recreate the
    # retired projection tables.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    raven_owner_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, nullable=True)
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_query_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_source_revision: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    # Library provenance is metadata only.  It preserves an auditable source
    # version/page without copying source text or a private storage path.
    rag_library_resource_id: Mapped[UUID | None] = mapped_column(nullable=True)
    rag_library_version_id: Mapped[UUID | None] = mapped_column(nullable=True)
    rag_library_page: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    # Canonical compact JSON metadata for cross-page chunks.  It contains only
    # page numbers and source-global offsets, never extracted chunk text.
    rag_library_pages_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    rag_library_source_spans_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    rag_library_scope: Mapped[str | None] = mapped_column(String(16), nullable=True)
    query_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    # One retrieval request can select several chunks even when the current
    # NLP route has no persisted chat message or model-run binding yet.
    retrieval_request_id: Mapped[UUID] = mapped_column(nullable=False)
    model_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("model_runs.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    collection_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Historical external document IDs are bounded by request validation, but
    # storing this nullable, non-indexed field off-page preserves MariaDB's
    # inline-row budget as native provenance columns evolve.
    document_id: Mapped[str | None] = mapped_column(Text(), nullable=True)
    chunk_id: Mapped[str] = mapped_column(String(255), nullable=False)
    selected_rank: Mapped[int] = mapped_column(Integer(), nullable=False)
    # Raw dense similarity is nullable because a hybrid sparse-only hit has
    # no dense score.  RRF is retained separately as ordering evidence and is
    # never substituted into this field.
    vector_score: Mapped[float | None] = mapped_column(Float(), nullable=True)
    sparse_score: Mapped[float | None] = mapped_column(Float(), nullable=True)
    fused_rank_score: Mapped[float | None] = mapped_column(Float(), nullable=True)
    reranker_score: Mapped[float | None] = mapped_column(Float(), nullable=True)
    score_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    collection_policy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # True only when the delivered answer cited this candidate's label
    # ``[S<selected_rank>]``.  Uncited candidates stay recorded for audit and
    # are never displayed as citations.
    cited: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False, server_default=text("0"))
    recorded_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )

    __table_args__ = (
        Index("uq_retrieval_results_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_retrieval_results_chat_recorded", "chat_id", "recorded_at", "id"),
        Index("ix_retrieval_results_raven_owner_recorded", "raven_owner_user_id", "recorded_at", "id"),
        Index("ix_retrieval_results_request_rank", "retrieval_request_id", "selected_rank", "id"),
        Index("ix_retrieval_results_run_rank", "model_run_id", "selected_rank", "id"),
        Index("ix_retrieval_results_library_version", "rag_library_version_id", "recorded_at", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
