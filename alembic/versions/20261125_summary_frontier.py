"""Preserve the latest source of a coalesced summary without changing its identity."""
import sqlalchemy as sa
from alembic import op
from scr.DB.migration import owned_table_name

revision = "20261125_summary_frontier"
down_revision = "20261125_reply_lookup"
branch_labels = None
depends_on = None
TABLE = "rag_chat_jobs"


def upgrade() -> None:
    table = owned_table_name(TABLE)
    op.add_column(table, sa.Column("summary_frontier_question_id", sa.String(255), nullable=True))
    op.add_column(table, sa.Column("summary_frontier_revision", sa.Integer(), nullable=True))
    op.add_column(table, sa.Column("summary_frontier_question", sa.Text(), nullable=True))


def downgrade() -> None:
    table = owned_table_name(TABLE)
    op.drop_column(table, "summary_frontier_question")
    op.drop_column(table, "summary_frontier_revision")
    op.drop_column(table, "summary_frontier_question_id")
