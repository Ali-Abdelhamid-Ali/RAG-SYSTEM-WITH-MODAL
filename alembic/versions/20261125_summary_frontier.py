"""Preserve the latest source of a coalesced summary without changing its identity.

The unindexed frontier identifier uses off-page TEXT on this wide ledger.
Downgrades share the conditional recovery for exhausted MariaDB instant-DDL
slots, including when rolling back through this revision to an older head.
"""
import sqlalchemy as sa
from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size, owned_table_name

revision = "20261125_summary_frontier"
down_revision = "20261125_reply_lookup"
branch_labels = None
depends_on = None
TABLE = "rag_chat_jobs"


def upgrade() -> None:
    table = owned_table_name(TABLE)
    op.add_column(table, sa.Column("summary_frontier_question_id", sa.Text(), nullable=True))
    op.add_column(table, sa.Column("summary_frontier_revision", sa.Integer(), nullable=True))
    op.add_column(table, sa.Column("summary_frontier_question", sa.Text(), nullable=True))


def downgrade() -> None:
    table = owned_table_name(TABLE)
    drop_column_reclaiming_row_size(op.get_bind(), table, "summary_frontier_question")
    drop_column_reclaiming_row_size(op.get_bind(), table, "summary_frontier_revision")
    drop_column_reclaiming_row_size(op.get_bind(), table, "summary_frontier_question_id")
