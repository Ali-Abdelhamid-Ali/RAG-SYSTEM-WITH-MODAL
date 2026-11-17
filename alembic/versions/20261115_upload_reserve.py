"""Record planned private upload paths before filesystem writes."""
from alembic import op
import sqlalchemy as sa
from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name

revision = "20261115_upload_reserve"
down_revision = "20261115_semantic_receipt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(owned_table_name("rag_private_upload_reservations"),
        sa.Column("version_id", sa.Uuid(), primary_key=True),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        sa.Column("site", sa.String(255), nullable=False),
        sa.Column("owner_user_id", ERP_USER_NAME, nullable=False),
        sa.Column("identity_epoch", sa.CHAR(64), nullable=False),
        sa.Column("relative_path", sa.String(512), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("upload_reservation_downgrade_requires_empty_ledger")
    table = owned_table_name("rag_private_upload_reservations")
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
        raise RuntimeError("upload_reservation_downgrade_refuses_progress_loss")
    op.drop_table(table)
