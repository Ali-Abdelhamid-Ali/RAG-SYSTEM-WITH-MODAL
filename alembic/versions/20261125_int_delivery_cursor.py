"""Durable channel scans and shared reply reservations in the inbox ledger.

The validated, unindexed scan payload uses TEXT to keep it off the inline
utf8mb4 row-size budget; the reply key remains a bounded indexed identifier.
"""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261125_int_delivery_cursor"
down_revision = "20261125_l4_library_lineage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = owned_table_name("rag_raven_inbox_cursors")
    for column in (
        sa.Column("scan_json", sa.Text(), nullable=True),
        sa.Column("reply_key", sa.String(255), nullable=True),
        sa.Column("reply_channel_id", sa.String(255), nullable=True),
        sa.Column("delivery_state", sa.String(16), nullable=True),
        sa.Column("delivery_final_started", sa.Boolean(), nullable=True),
    ):
        op.add_column(table, column)
    op.create_unique_constraint("uq_rag_raven_reply_key", table, ["reply_key"])


def downgrade() -> None:
    table = owned_table_name("rag_raven_inbox_cursors")
    # An unresolved send may already exist at Raven. Dropping its reservation
    # could permit another send after rollback; require explicit reconciliation.
    if op.get_context().as_sql:
        raise RuntimeError("delivery_cursor_downgrade_requires_database_check")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} WHERE reply_key IS NOT NULL OR scan_json IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("delivery_cursor_downgrade_refuses_inflight_state_loss")
    op.drop_constraint("uq_rag_raven_reply_key", table, type_="unique")
    for name in ("delivery_final_started", "delivery_state", "reply_channel_id", "reply_key", "scan_json"):
        op.drop_column(table, name)
