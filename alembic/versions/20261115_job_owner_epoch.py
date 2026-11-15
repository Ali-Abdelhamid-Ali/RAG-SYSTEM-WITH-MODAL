"""Pin new native answer jobs to the verified account creation epoch."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261115_job_owner_epoch"
down_revision = "20261115_checkpoint_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(owned_table_name("rag_chat_jobs"), sa.Column("owner_identity_epoch", sa.CHAR(64), nullable=True))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("job_epoch_downgrade_requires_empty_column")
    table = owned_table_name("rag_chat_jobs")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} WHERE owner_identity_epoch IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("job_epoch_downgrade_refuses_identity_loss")
    op.drop_column(table, "owner_identity_epoch")
