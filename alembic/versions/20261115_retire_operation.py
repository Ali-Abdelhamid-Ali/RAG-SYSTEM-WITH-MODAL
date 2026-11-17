"""Create retirement history and the per-subject active-operation fence."""
from alembic import op
import sqlalchemy as sa
from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name

revision = "20261115_retire_operation"
down_revision = "20261115_job_owner_epoch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    options = dict(mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")
    op.create_table(owned_table_name("rag_identity_retirement_subjects"),
        sa.Column("site", sa.String(255), primary_key=True),
        sa.Column("owner_user_id", ERP_USER_NAME, primary_key=True),
        sa.Column("active_reference", sa.String(64), nullable=True), **options)
    op.create_table(owned_table_name("rag_identity_retirement_operations"),
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("site", sa.String(255), nullable=False),
        sa.Column("owner_user_id", ERP_USER_NAME, nullable=False),
        sa.Column("identity_epoch", sa.CHAR(64), nullable=False),
        sa.Column("state", sa.String(24), nullable=False), **options)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("retirement_operation_downgrade_requires_empty_ledger")
    operations = owned_table_name("rag_identity_retirement_operations")
    subjects = owned_table_name("rag_identity_retirement_subjects")
    if any(op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() for table in (operations, subjects)):
        raise RuntimeError("retirement_operation_downgrade_refuses_progress_loss")
    op.drop_table(operations)
    op.drop_table(subjects)
