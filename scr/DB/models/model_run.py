"""One durable record for each real API-to-gateway model invocation."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME, external_user_name
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class ModelRun(Base):
    """A lifecycle record started immediately before an actual gateway call."""

    __tablename__ = "model_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Legacy projection fields stay nullable for native-only Raven rows.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    raven_owner_user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME, ForeignKey(external_user_name, ondelete="CASCADE", onupdate="CASCADE"), nullable=True
    )
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_triggering_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_source_revision: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    raven_answer_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    triggering_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    answer_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    logical_request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gateway_request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    invocation_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    upstream_http_status: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    failure_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    configured_model: Mapped[str] = mapped_column(String(255), nullable=False)
    returned_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Protected operational telemetry.  These contain only the rendered text
    # prompt and an allowlisted request shape, never headers, URLs, or binary
    # attachments.  They remain nullable for runs recorded before capture.
    prompt_messages: Mapped[list[dict[str, str]] | None] = mapped_column(JSON(), nullable=True)
    request_parameters: Mapped[dict[str, object] | None] = mapped_column(JSON(), nullable=True)
    input_attachment: Mapped[dict[str, object] | None] = mapped_column(JSON(), nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())
    completed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    usage_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        Index("uq_model_runs_raven_provenance_key", "raven_provenance_key", unique=True),
        Index("ix_model_runs_started_at", "started_at", "id"),
        Index("ix_model_runs_chat_started", "chat_id", "started_at", "id"),
        Index("ix_model_runs_raven_owner_started", "raven_owner_user_id", "started_at", "id"),
        Index("ix_model_runs_raven_channel_started", "raven_site", "raven_channel_id", "started_at", "id"),
        Index("ix_model_runs_outcome_started", "outcome", "started_at", "id"),
        Index("ix_model_runs_logical_request", "logical_request_id"),
        Index("ix_model_runs_gateway_request", "gateway_request_id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
