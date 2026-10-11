"""Human-curated training drafts, never automatic model-training inputs."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp
from .raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


class TrainingExample(Base):
    """A verified question/reply snapshot awaiting an explicit human decision."""

    __tablename__ = "training_examples"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Immutable legacy references remain nullable historical metadata. Native
    # question/answer identifiers are the active provenance after cutover.
    chat_id: Mapped[UUID | None] = mapped_column(nullable=True)
    question_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    answer_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    raven_owner_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, nullable=True)
    raven_site: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_channel_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_question_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_answer_message_id: Mapped[str | None] = mapped_column(RAVEN_IDENTIFIER, nullable=True)
    raven_provenance_key: Mapped[str | None] = mapped_column(RAVEN_PROVENANCE_KEY, nullable=True)
    source_feedback_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("message_feedback.id", ondelete="SET NULL"), nullable=True
    )
    model_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("model_runs.id", ondelete="SET NULL"), nullable=True
    )
    prompt_snapshot: Mapped[str] = mapped_column(Text(), nullable=False)
    completion_snapshot: Mapped[str] = mapped_column(Text(), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False, server_default=text("0"))
    review_version: Mapped[int] = mapped_column(Integer(), nullable=False, default=0, server_default=text("0"))
    review_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    reviewer_user_id: Mapped[str | None] = mapped_column(
        ERP_USER_NAME, nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTC_DATETIME, nullable=False, default=utc_now, onupdate=utc_now, server_default=utc_timestamp()
    )

    __table_args__ = (
        Index("uq_training_examples_raven_provenance_key", "raven_provenance_key", unique=True),
        UniqueConstraint("answer_message_id", name="uq_training_examples_answer_message"),
        Index("ix_training_examples_review_created", "review_state", "created_at", "id"),
        Index("ix_training_examples_export", "dataset_version", "review_state", "eligible", "created_at", "id"),
        Index("ix_training_examples_chat_created", "chat_id", "created_at", "id"),
        Index("ix_training_examples_raven_owner_created", "raven_owner_user_id", "created_at", "id"),
        # Replaces the index MariaDB created implicitly for the dropped
        # ``tabUser`` foreign key. The identity retention sweep
        # (``scr.DB.migration.purge_retired_identity``) scans by this
        # column, so losing the index would turn it into a table scan.
        Index("ix_training_examples_reviewer", "reviewer_user_id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        },
    )
