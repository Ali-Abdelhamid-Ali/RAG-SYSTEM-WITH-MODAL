"""Index reply lookup within a student's native conversation."""
from alembic import op
from scr.DB.migration import owned_table_name

revision = "20261125_reply_lookup"
down_revision = "20261109_owner_epoch"
branch_labels = None
depends_on = None

INDEX = "ix_rag_chat_jobs_owner_channel_reply"
TABLE = "rag_chat_jobs"


def upgrade() -> None:
    # A 100-character reply prefix keeps the utf8mb4 key under InnoDB's
    # 3072-byte limit. The query still checks the full reply identifier.
    op.create_index(INDEX, owned_table_name(TABLE),
                    ["owner_user_id", "site", "channel_id", "raven_reply_message_id"],
                    mysql_length={"raven_reply_message_id": 100})


def downgrade() -> None:
    op.drop_index(INDEX, table_name=owned_table_name(TABLE))
