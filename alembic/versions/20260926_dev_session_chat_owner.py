"""Add a local-development session owner for anonymous chat testing."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name


revision = "20260926_dev_session_chat_owner"
down_revision = "20260926_chat_memory"
branch_labels = None
depends_on = None

_DEV_SESSION_COLUMN = sa.Column(
    "dev_session_id",
    sa.String(64).with_variant(mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb"),
    nullable=True,
)
_OWNER_CONSTRAINT = (
    "(user_id IS NOT NULL AND dev_session_id IS NULL) OR "
    "(user_id IS NULL AND dev_session_id IS NOT NULL AND LENGTH(dev_session_id) = 64)"
)
_TRIGGER_OWNER_CONSTRAINT = _OWNER_CONSTRAINT.replace("user_id", "NEW.user_id").replace(
    "dev_session_id", "NEW.dev_session_id"
)


def _owner_trigger(name: str, event: str) -> str:
    return f"""
    CREATE TRIGGER {name}
    BEFORE {event} ON chats
    FOR EACH ROW
    BEGIN
        IF NOT ({_TRIGGER_OWNER_CONSTRAINT}) THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = 'chats requires exactly one valid owner';
        END IF;
    END
    """


def upgrade() -> None:
    chats = owned_table_name("chats")
    op.alter_column(chats, "user_id", existing_type=ERP_USER_NAME, nullable=True)
    op.add_column(chats, _DEV_SESSION_COLUMN)
    op.execute(_owner_trigger("rag_chats_owner_insert", "INSERT"))
    op.execute(_owner_trigger("rag_chats_owner_update", "UPDATE"))
    op.create_index(
        "ix_chats_dev_session_last_message",
        chats,
        ["dev_session_id", sa.text("last_message_at DESC"), "id"],
    )


def downgrade() -> None:
    chats = owned_table_name("chats")
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT 1 FROM chats WHERE dev_session_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("cannot remove development-session ownership while anonymous chats exist")
    op.execute("DROP TRIGGER rag_chats_owner_update")
    op.execute("DROP TRIGGER rag_chats_owner_insert")
    op.drop_index("ix_chats_dev_session_last_message", table_name=chats)
    op.drop_column(chats, "dev_session_id")
    op.alter_column(chats, "user_id", existing_type=ERP_USER_NAME, nullable=False)
