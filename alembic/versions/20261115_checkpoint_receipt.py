"""Record swept checkpoint scopes without retaining message content."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261115_checkpoint_receipt"
down_revision = "20261115_image_reserve"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(owned_table_name("rag_retirement_checkpoint_receipts"),
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("prefix", sa.String(78), primary_key=True),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("checkpoint_receipt_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_retirement_checkpoint_receipts")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
        raise RuntimeError("checkpoint_receipt_downgrade_refuses_evidence_loss")
    op.drop_table(table)
