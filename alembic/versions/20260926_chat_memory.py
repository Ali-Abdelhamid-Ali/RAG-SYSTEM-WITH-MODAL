"""Add bounded chat-summary metadata and explicit student memory facts."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260926_chat_memory"
down_revision = "20260926_chat_history"
branch_labels = None
depends_on = None

utc_datetime = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def upgrade() -> None:
    op.add_column(owned_table_name("chats"), sa.Column("summary_through_message_id", sa.Uuid(as_uuid=True), nullable=True))
    op.add_column(
        owned_table_name("chats"),
        sa.Column("summary_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(owned_table_name("chats"), sa.Column("summary_updated_at", utc_datetime, nullable=True))

    op.create_table(
        owned_table_name("user_memory_facts"),
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", ERP_USER_NAME, nullable=False),
        sa.Column("approved_by_user_id", ERP_USER_NAME, nullable=False),
        sa.Column("source_chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_message_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("approved_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("last_used_at", utc_datetime, nullable=True),
        sa.Column("expires_at", utc_datetime, nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["tabUser.name"], ondelete="CASCADE", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["approved_by_user_id"], ["tabUser.name"], ondelete="CASCADE", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["source_chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_message_id"], ["messages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(
        "ix_user_memory_facts_user_approved",
        owned_table_name("user_memory_facts"),
        ["user_id", "approved_at", "id"],
    )
    op.create_index(
        "ix_user_memory_facts_source_message",
        owned_table_name("user_memory_facts"),
        ["source_message_id"],
    )


def downgrade() -> None:
    op.drop_table(owned_table_name("user_memory_facts"))
    op.drop_column(owned_table_name("chats"), "summary_updated_at")
    op.drop_column(owned_table_name("chats"), "summary_version")
    op.drop_column(owned_table_name("chats"), "summary_through_message_id")
