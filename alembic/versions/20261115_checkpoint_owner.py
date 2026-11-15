"""Record ownership of newly written native checkpoint scopes.

Historical rows are not inferred here. A separate audited backfill must prove
both ownership and completeness before retirement can use this ledger alone.
"""
from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name
from scr.DB.external_user import ERP_USER_NAME

revision = "20261115_checkpoint_owner"
down_revision = "20261109_owner_epoch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = owned_table_name("rag_checkpoint_ownership")
    op.create_table(
        table,
        sa.Column("prefix", sa.String(78), primary_key=True),
        sa.Column("owner_user_id", ERP_USER_NAME, nullable=False),
        sa.Column("identity_epoch", sa.CHAR(64), nullable=False),
        sa.Column("site", sa.String(255), nullable=False),
        sa.Column("channel_id", sa.String(255), nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_checkpoint_ownership_owner_epoch", table, ["owner_user_id", "identity_epoch"])


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("checkpoint_ownership_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_checkpoint_ownership")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None:
        raise RuntimeError("checkpoint_ownership_downgrade_refuses_ownership_loss")
    op.drop_index("ix_checkpoint_ownership_owner_epoch", table_name=table)
    op.drop_table(table)
