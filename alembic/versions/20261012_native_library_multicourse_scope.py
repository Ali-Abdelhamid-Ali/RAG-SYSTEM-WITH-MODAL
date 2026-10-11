"""Record image-free multi-course prompt scopes for native Raven state."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name

revision = "20261012_library_multicourse"
down_revision = "20261011_library_spans"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = owned_table_name("user_memory_facts")
    columns = {str(column["name"]) for column in sa.inspect(op.get_bind()).get_columns(table)}
    if "rag_library_selection_scope_digest" not in columns:
        op.add_column(table, sa.Column("rag_library_selection_scope_digest", sa.String(64), nullable=True))


def downgrade() -> None:
    table = owned_table_name("user_memory_facts")
    bind = op.get_bind()
    columns = {str(column["name"]) for column in sa.inspect(bind).get_columns(table)}
    if "rag_library_selection_scope_digest" not in columns:
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE rag_library_selection_scope_digest IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("cannot downgrade while native library multi-course scope exists")
    op.drop_column(table, "rag_library_selection_scope_digest")
