"""The files an answer job waits for (B9, release 2026-11-08); additive, owned DB only.

* ``rag_chat_jobs.pending_file_keys_json`` -- nullable ``TEXT``: canonical JSON
  of the library staging keys (``raven-<message id>``) of the student files
  sent with the question (``scr.DB.schemas.pending_files``).  NULL waits for
  nothing.  Keys only, never a name, a title or content.

The downgrade refuses while any job still names a file (dropping the column
would answer that question without its file) and refuses to render offline.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size
from scr.DB.migration import owned_table_name

revision = "20261109_pending_file_keys"
down_revision = "20261109_pdf_component"
branch_labels = None
depends_on = None

TABLE = "rag_chat_jobs"
COLUMN = "pending_file_keys_json"


def _columns(bind) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(owned_table_name(TABLE))}


def upgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or COLUMN not in _columns(op.get_bind()):
        op.add_column(table, sa.Column(COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("pending_file_keys_downgrade_requires_proof_of_no_waiting_job")
    bind = op.get_bind()
    table = owned_table_name(TABLE)
    if COLUMN not in _columns(bind):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("pending_file_keys_downgrade_refuses_waiting_job_loss")
    _drop_column_reclaiming_row_size(bind, table, COLUMN)
