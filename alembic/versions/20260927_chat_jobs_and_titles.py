"""Add conservative title provenance and the durable Raven chat job ledger."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260927_chat_jobs_and_titles"
down_revision = "20260926_dev_session_chat_owner"
branch_labels = None
depends_on = None

utc_datetime = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def upgrade() -> None:
    chats = owned_table_name("chats")
    # Existing titles have unknown provenance.  Marking each as manual is
    # conservative: no asynchronous generation can replace a student's title.
    op.add_column(
        chats,
        sa.Column("title_source", sa.String(length=16), nullable=False, server_default=sa.text("'manual'")),
    )
    # New rows created after this revision can be eligible for one generated
    # title, while every pre-existing row remains protected as manual.
    op.alter_column(
        chats,
        "title_source",
        existing_type=sa.String(length=16),
        existing_nullable=False,
        server_default=sa.text("'default'"),
    )

    jobs = owned_table_name("rag_chat_jobs")
    op.create_table(
        jobs,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("job_key", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("owner_user_id", ERP_USER_NAME, nullable=False),
        sa.Column("site", sa.String(length=255), nullable=False),
        sa.Column("channel_id", sa.String(length=255), nullable=False),
        sa.Column("question_message_id", sa.String(length=255), nullable=False),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column("question_digest", sa.String(length=64), nullable=True),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("reply_message_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("answer_message_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("summary_coalesce_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("state", sa.String(length=16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("lease_fence", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("lease_expires_at", utc_datetime, nullable=True),
        sa.Column("generation_started_at", utc_datetime, nullable=True),
        sa.Column("available_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("accepted_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("updated_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("completed_at", utc_datetime, nullable=True),
        sa.Column("failure_kind", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["tabUser.name"], ondelete="CASCADE", onupdate="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_key", name="uq_rag_chat_jobs_job_key"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(
        "ix_rag_chat_jobs_claim_generation",
        jobs,
        ["state", "available_at", "accepted_at", "id"],
    )
    op.create_index(
        "ix_rag_chat_jobs_claim_delivery",
        jobs,
        ["state", "lease_expires_at", "accepted_at", "id"],
    )
    op.create_index(
        "ix_rag_chat_jobs_channel_order",
        jobs,
        ["owner_user_id", "site", "channel_id", "state", "accepted_at", "id"],
    )
    op.create_index(
        "ix_rag_chat_jobs_owner_accepted",
        jobs,
        ["owner_user_id", "accepted_at", "id"],
    )


def downgrade() -> None:
    jobs = owned_table_name("rag_chat_jobs")
    connection = op.get_bind()
    # Even delivered jobs are durable request history.  An operator must
    # explicitly archive/purge them before a destructive schema downgrade.
    if connection.execute(sa.text("SELECT 1 FROM rag_chat_jobs LIMIT 1")).first():
        raise RuntimeError("cannot remove rag_chat_jobs while durable job history exists")
    op.drop_table(jobs)
    op.drop_column(owned_table_name("chats"), "title_source")
