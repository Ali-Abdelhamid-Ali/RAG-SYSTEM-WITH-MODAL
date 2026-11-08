"""Operator switches of an ``lms_sync`` job (release 2026-11-08, C2); additive, owned DB only.

* ``rag_library_jobs.lms_sync_options`` -- nullable ``TEXT``: canonical JSON of
  ``LmsSyncOptions`` (``confirm_mass_withdrawal``, ``force_restage``); NULL is
  all switches off (and every job written before this revision).

No index, no foreign key.  The downgrade refuses while any job carries
options (dropping the column would silently lose an operator's switch) and
refuses to render offline (``--sql``).
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size
from scr.DB.migration import owned_table_name

revision = "20261109_lms_sync_options"
down_revision = "20261024_mobile_conversations"
branch_labels = None
depends_on = None

TABLE = "rag_library_jobs"
COLUMN = "lms_sync_options"


def _columns(bind) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(owned_table_name(TABLE))}


def upgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or COLUMN not in _columns(op.get_bind()):
        op.add_column(table, sa.Column(COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("lms_sync_options_downgrade_requires_proof_of_no_options")
    bind = op.get_bind()
    table = owned_table_name(TABLE)
    if COLUMN not in _columns(bind):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("lms_sync_options_downgrade_refuses_option_loss")
    _drop_column_reclaiming_row_size(bind, table, COLUMN)
