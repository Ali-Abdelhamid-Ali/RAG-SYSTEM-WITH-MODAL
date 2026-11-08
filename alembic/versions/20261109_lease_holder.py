"""Index search leases by holder (B1, release 2026-11-08); additive, owned DB only.

A search request leases every version it may read under one ``holder`` and,
since B1, releases them all in one ``DELETE ... WHERE holder = ?``.  Without an
index that statement scans the whole lease table (and, under InnoDB, locks
what it scans).  ``ix_rag_library_search_leases_holder (holder, id)`` makes it
a range read of exactly that request's rows.

The downgrade drops the index only; no row is touched.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import owned_table_name

revision = "20261109_lease_holder"
down_revision = "20261109_lms_sync_options"
branch_labels = None
depends_on = None

TABLE = "rag_library_search_leases"
INDEX = "ix_rag_library_search_leases_holder"
COLUMNS = ["holder", "id"]


def _indexes(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or INDEX not in _indexes(op.get_bind(), table):
        op.create_index(INDEX, table, COLUMNS)


def downgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or INDEX in _indexes(op.get_bind(), table):
        op.drop_index(INDEX, table_name=table)
