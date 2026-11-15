"""Record per-version semantic sweep evidence for retirement."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261115_semantic_receipt"
down_revision = "20261115_retire_operation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(owned_table_name("rag_retirement_semantic_receipts"),
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("version_id", sa.Uuid(), primary_key=True),
        sa.Column("root_fingerprint", sa.CHAR(64), nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("semantic_receipt_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_retirement_semantic_receipts")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
        raise RuntimeError("semantic_receipt_downgrade_refuses_evidence_loss")
    op.drop_table(table)
