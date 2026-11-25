"""Record the active source of a reindexed library version."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = "20261125_l4_library_lineage"
down_revision = "20261125_summary_frontier"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(owned_table_name("rag_library_versions"), sa.Column("reindex_source_id", sa.Uuid(), nullable=True))
    op.add_column(owned_table_name("rag_library_resources"), sa.Column("retitle_token", sa.String(32), nullable=True))
    op.create_index("ix_l4_library_original_path", owned_table_name("rag_library_versions"), ["original_relative_path"])


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError("library_lineage_downgrade_requires_database_check")
    bind = op.get_bind()
    versions = owned_table_name("rag_library_versions")
    resources = owned_table_name("rag_library_resources")
    if bind.execute(sa.text(f"SELECT 1 FROM {versions} WHERE reindex_source_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("library_lineage_downgrade_refuses_lineage_loss")
    if bind.execute(sa.text(f"SELECT 1 FROM {resources} WHERE retitle_token IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("library_lineage_downgrade_refuses_pending_retitle_loss")
    op.drop_index("ix_l4_library_original_path", table_name=owned_table_name("rag_library_versions"))
    op.drop_column(owned_table_name("rag_library_resources"), "retitle_token")
    op.drop_column(owned_table_name("rag_library_versions"), "reindex_source_id")
