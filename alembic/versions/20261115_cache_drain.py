"""Persist the post-revocation positive-cache expiry deadline."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name
from scr.DB.models.base import UTC_DATETIME

revision = "20261115_cache_drain"
down_revision = "20261115_checkpoint_receipt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(owned_table_name("rag_retirement_cache_drains"),
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("revoked_at", UTC_DATETIME, nullable=False),
        sa.Column("started_at", UTC_DATETIME, nullable=True),
        sa.Column("not_before", UTC_DATETIME, nullable=True),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("cache_drain_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_retirement_cache_drains")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
        raise RuntimeError("cache_drain_downgrade_refuses_evidence_loss")
    op.drop_table(table)
