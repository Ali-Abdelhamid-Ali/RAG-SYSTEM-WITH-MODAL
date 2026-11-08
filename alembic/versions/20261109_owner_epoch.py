"""Which account owns a private file (B10, release 2026-11-08); additive, owned DB only.

A student deleted and created again under the same e-mail is a new account,
but ``owner_user_id`` (the e-mail) is the same, so the new account read the
old one's private files.  ``rag_library_resources.owner_identity_epoch`` --
nullable ``CHAR(64)``, ``sha256(owner|User.creation)`` -- names the account; a
private read requires it to match the actor's epoch.  NULL (every row before
this revision) belongs to whoever holds the name until
``tools/library_backfill_identity_epoch.py`` fills it from Frappe.

The downgrade refuses while any row carries an epoch (dropping it would give
a re-created account the old account's files) and refuses to render offline.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size
from scr.DB.migration import owned_table_name

revision = "20261109_owner_epoch"
down_revision = "20261109_pending_file_keys"
branch_labels = None
depends_on = None

TABLE = "rag_library_resources"
COLUMN = "owner_identity_epoch"


def _columns(bind) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(owned_table_name(TABLE))}


def upgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or COLUMN not in _columns(op.get_bind()):
        op.add_column(table, sa.Column(COLUMN, sa.CHAR(length=64), nullable=True))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("owner_epoch_downgrade_requires_proof_of_no_epoch")
    bind = op.get_bind()
    table = owned_table_name(TABLE)
    if COLUMN not in _columns(bind):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("owner_epoch_downgrade_refuses_account_binding_loss")
    _drop_column_reclaiming_row_size(bind, table, COLUMN)
