"""Create RAG-owned chat history tables after validating the ERP user key."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import validate_external_user_name
from scr.DB.migration import owned_table_name


revision = "20260926_chat_history"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    validate_external_user_name(connection)

    op.create_table(
        owned_table_name("chats"),
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", erp_user_name, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False, server_default=sa.text("'New Chat'")),
        sa.Column("created_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("last_message_at", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("summary_token_count", sa.Integer(), nullable=True),
        sa.Column("total_tokens_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["tabUser.name"], ondelete="CASCADE", onupdate="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(
        "ix_chats_user_last_message",
        owned_table_name("chats"),
        ["user_id", sa.text("last_message_at DESC"), "id"],
    )

    op.create_table(
        owned_table_name("messages"),
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("chat_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("timestamp", utc_datetime, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.Column("token_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("response_time_ms", sa.Integer(), nullable=True),
        sa.Column("model_used", sa.String(length=255), nullable=False, server_default=sa.text("''")),
        sa.Column("error_flag", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("feedback", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(
        "ix_messages_chat_timestamp", owned_table_name("messages"), ["chat_id", "timestamp", "id"]
    )
    op.create_index(
        "ix_messages_chat_role_timestamp",
        owned_table_name("messages"),
        ["chat_id", "role", "timestamp", "id"],
    )


def downgrade() -> None:
    # MariaDB may choose ix_messages_chat_timestamp as the supporting index
    # for messages.chat_id's FK, so dropping that index first is invalid.
    # Dropping the owned tables removes their indexes and constraints together.
    op.drop_table(owned_table_name("messages"))
    op.drop_table(owned_table_name("chats"))
erp_user_name = sa.String(length=140).with_variant(
    mysql.VARCHAR(140, collation="utf8mb4_unicode_ci"), "mysql", "mariadb"
)
utc_datetime = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")
