"""Create the bounded SQL retirement receipt."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261115_sql_receipt"
down_revision = "20261115_cache_drain"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(owned_table_name("rag_retirement_sql_receipts"),
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("counts_json", sa.Text(), nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError("sql_receipt_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_retirement_sql_receipts")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
        raise RuntimeError("sql_receipt_downgrade_refuses_progress_loss")
    op.drop_table(table)
