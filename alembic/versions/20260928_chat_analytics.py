"""Add bounded, owned analytics and human-curated training tables."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260928_chat_analytics"
down_revision = "20260927_chat_jobs_and_titles"
branch_labels = None
depends_on = None

utc_datetime = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def upgrade() -> None:
    model_runs = owned_table_name("model_runs")
    op.create_table(
        model_runs,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("triggering_message_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("answer_message_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("logical_request_id", sa.String(length=255), nullable=True),
        sa.Column("gateway_request_id", sa.String(length=255), nullable=True),
        sa.Column("invocation_kind", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("upstream_http_status", sa.Integer(), nullable=True),
        sa.Column("failure_kind", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("configured_model", sa.String(length=255), nullable=False),
        sa.Column("returned_model", sa.String(length=255), nullable=True),
        sa.Column("prompt_version", sa.String(length=255), nullable=True),
        sa.Column("started_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("completed_at", utc_datetime, nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("cached_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_source", sa.String(length=32), nullable=True),
        sa.Column("finish_reason", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["triggering_message_id"], ["messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["answer_message_id"], ["messages.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_model_runs_started_at", model_runs, ["started_at", "id"])
    op.create_index("ix_model_runs_chat_started", model_runs, ["chat_id", "started_at", "id"])
    op.create_index("ix_model_runs_outcome_started", model_runs, ["outcome", "started_at", "id"])
    op.create_index("ix_model_runs_logical_request", model_runs, ["logical_request_id"])
    op.create_index("ix_model_runs_gateway_request", model_runs, ["gateway_request_id"])

    events = owned_table_name("chat_events")
    op.create_table(
        events,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("ui_session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("bucket_started_at", utc_datetime, nullable=False),
        sa.Column("received_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "ui_session_id", "event_type", "bucket_started_at", name="uq_chat_events_session_type_bucket"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_chat_events_chat_received", events, ["chat_id", "received_at", "id"])
    op.create_index("ix_chat_events_chat_bucket", events, ["chat_id", "bucket_started_at", "id"])
    op.create_index("ix_chat_events_type_received", events, ["event_type", "received_at", "id"])
    op.create_index("ix_chat_events_session_received", events, ["ui_session_id", "received_at", "id"])

    feedback = owned_table_name("message_feedback")
    op.create_table(
        feedback,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("message_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("feedback", sa.String(length=64), nullable=True),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("suggested_answer", sa.Text(), nullable=True),
        sa.Column("created_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("updated_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["message_id"], ["messages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("message_id"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_message_feedback_chat_updated", feedback, ["chat_id", "updated_at", "id"])

    retrieval = owned_table_name("retrieval_results")
    op.create_table(
        retrieval,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("query_message_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("retrieval_request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("model_run_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("collection_name", sa.String(length=255), nullable=False),
        sa.Column("document_id", sa.String(length=255), nullable=True),
        sa.Column("chunk_id", sa.String(length=255), nullable=False),
        sa.Column("selected_rank", sa.Integer(), nullable=False),
        sa.Column("vector_score", sa.Float(), nullable=True),
        sa.Column("reranker_score", sa.Float(), nullable=True),
        sa.Column("recorded_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["query_message_id"], ["messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["model_run_id"], ["model_runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_retrieval_results_chat_recorded", retrieval, ["chat_id", "recorded_at", "id"])
    op.create_index("ix_retrieval_results_request_rank", retrieval, ["retrieval_request_id", "selected_rank", "id"])
    op.create_index("ix_retrieval_results_run_rank", retrieval, ["model_run_id", "selected_rank", "id"])

    examples = owned_table_name("training_examples")
    op.create_table(
        examples,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("question_message_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("answer_message_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_feedback_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("model_run_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("prompt_snapshot", sa.Text(), nullable=False),
        sa.Column("completion_snapshot", sa.Text(), nullable=False),
        sa.Column("dataset_version", sa.String(length=64), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("review_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("review_state", sa.String(length=16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("reviewer_user_id", ERP_USER_NAME, nullable=True),
        sa.Column("reviewed_at", utc_datetime, nullable=True),
        sa.Column("created_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("updated_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["question_message_id"], ["messages.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["answer_message_id"], ["messages.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_feedback_id"], ["message_feedback.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["model_run_id"], ["model_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reviewer_user_id"], ["tabUser.name"], ondelete="SET NULL", onupdate="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("answer_message_id", name="uq_training_examples_answer_message"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_training_examples_review_created", examples, ["review_state", "created_at", "id"])
    op.create_index("ix_training_examples_export", examples, ["dataset_version", "review_state", "eligible", "created_at", "id"])
    op.create_index("ix_training_examples_chat_created", examples, ["chat_id", "created_at", "id"])


def downgrade() -> None:
    connection = op.get_bind()
    tables = ("training_examples", "retrieval_results", "message_feedback", "chat_events", "model_runs")
    for name in tables:
        table = owned_table_name(name)
        if connection.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError(f"cannot remove {table} while analytics history exists")
    for name in tables:
        op.drop_table(owned_table_name(name))
