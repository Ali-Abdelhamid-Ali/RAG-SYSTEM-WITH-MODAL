"""Retain truthful hybrid retrieval score provenance on native analytics rows.

Why this downgrade can rebuild the table
----------------------------------------
MariaDB performs ``DROP COLUMN`` with ``ALGORITHM=INSTANT`` by default, which
does not reclaim the dropped column's space: InnoDB keeps one metadata slot
per instantly-dropped column, and every such slot counts against the
clustered index's ``8126``-byte row-size budget until the table is physically
rebuilt.  The budget is shared by every column ``retrieval_results`` has ever
dropped, so each pair of this revision's ``upgrade``/``downgrade`` permanently
consumes four slots of it.

Measured on the pinned server (MariaDB 11.8.9) against ``retrieval_results``,
starting from a freshly rebuilt table: the instant ``ADD``/``DROP`` pair
succeeds 350 times and the next ``DROP COLUMN`` fails with
``1118 ER_TOO_BIG_ROWSIZE``.  The count is identical for a ``TEXT`` scratch
column and for a ``VARCHAR(1000)`` one, which identifies the cost as a fixed
per-column metadata slot and not the dropped column's declared width.  At that
brink the pristine downgrade aborted with ``1118`` and left the version table
stranded on this revision.  One ``ALTER TABLE retrieval_results FORCE`` -- a
null rebuild that changes no column, index, constraint or row -- reclaims every
accumulated slot and the same ``DROP`` then succeeds.

A rebuild is ``O(table size)`` and holds the table, so issuing one
unconditionally would charge every rollback for a condition that needs
hundreds of previous rollbacks to arise.  Guessing a threshold is impossible:
``information_schema.INNODB_SYS_TABLES.N_COLS``, ``INNODB_SYS_COLUMNS`` and
``INNODB_SYS_FIELDS`` were each measured and none of them moves when a column
is instantly dropped, so no cheap precondition exists.  The failure itself is
the only instrument, and it is precise, local and non-destructive: the ``DROP``
either works or raises ``1118`` having changed nothing.  The drop is therefore
attempted at its normal instant cost and the rebuild is paid **only** on the
cycle that actually fails.

The recovery is repeated per revision rather than shared: its natural home is
beside ``owned_table_name`` in ``scr/DB/migration.py``, and until it lives
there a revision importing a sibling revision module would make applied
history depend on an import path Alembic does not guarantee.

The row-size budget is shared across the whole table, so a *forward*
``ADD COLUMN`` on ``retrieval_results`` can fail with the same ``1118``
because of slots left by earlier downgrades, with no downgrade in the failing
run at all.  That cannot be fixed from inside a revision: the remedy is one
``ALTER TABLE retrieval_results FORCE`` before re-running the migration.

The closing ``alter_column`` back to ``VARCHAR(255)`` is a ``COPY`` rebuild
and so reclaims the slots by itself -- but it runs *after* the four drops,
which is exactly why the drops need their own recovery: a table already at
the brink aborts the downgrade before it ever reaches that rebuild.

Where the row-size recovery lives
---------------------------------
The ``1118`` recovery this revision's ``downgrade`` depends on is
``drop_column_reclaiming_row_size`` in ``scr/DB/alembic_ownership.py``,
re-exported by ``scr/DB/migration.py`` and imported below through the same
statement this revision already used for ``owned_table_name``.  It was
previously copied into this file.  The objection on record against sharing --
that a revision importing a *sibling revision* would depend on an import path
Alembic does not guarantee -- is correct and unchanged: ``alembic`` loads a
revision with ``importlib.util.spec_from_file_location``
(``alembic.util.pyfiles.load_module_py``), the same call the test mirror under
``test/alembic/versions/`` makes, so ``__package__`` is ``''`` and no
sibling-revision import resolves.  An absolute ``scr.DB`` import is a
different thing: it resolves through ``sys.path`` under both loaders, which is
what all 21 applied revisions already rely on.  Nothing this revision *does*
changed; only the ``drop_column`` call is routed through the shared recovery.

The three names are bound under their former private spellings, so this
module's surface is exactly what it was: ``_ER_TOO_BIG_ROWSIZE`` is imported
and not called here because the test mirror under ``test/alembic/versions/``
asserts against it, and that mirror now pins the *same object* the shared
implementation exposes -- four copies that cannot drift because there is one
copy.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import (
    ER_TOO_BIG_ROWSIZE as _ER_TOO_BIG_ROWSIZE,
    drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size,
    is_row_size_error as _is_row_size_error,
    owned_table_name,
)


revision = "20261009_hybrid_provenance"
down_revision = "20261008_library_index_profile"
branch_labels = None
depends_on = None


_COLUMNS = (
    ("sparse_score", sa.Float()),
    ("fused_rank_score", sa.Float()),
    ("score_basis", sa.String(length=32)),
    ("collection_policy_version", sa.String(length=32)),
)
_OFFPAGE_LEGACY_COLUMN = "document_id"


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def _column_type(bind, table: str, name: str) -> str:
    for item in sa.inspect(bind).get_columns(table):
        if str(item["name"]) == name:
            return str(item["type"]).upper()
    raise RuntimeError(f"{table} is missing {name}")


def upgrade() -> None:
    """Add nullable provenance only; historical dense analytics stay valid."""
    bind = op.get_bind()
    table = owned_table_name("retrieval_results")
    existing = _columns(bind, table)
    # The legacy analytics row already contains several nullable utf8mb4
    # identifiers.  Move its non-indexed document ID off-page before adding
    # four more nullable hybrid fields; otherwise MariaDB can reject even a
    # FLOAT add with ER_TOO_BIG_ROWSIZE.  This preserves every legacy value.
    if _OFFPAGE_LEGACY_COLUMN in existing and "TEXT" not in _column_type(bind, table, _OFFPAGE_LEGACY_COLUMN):
        op.alter_column(
            table,
            _OFFPAGE_LEGACY_COLUMN,
            existing_type=sa.String(length=255),
            type_=sa.Text(),
            existing_nullable=True,
        )
    for name, datatype in _COLUMNS:
        if name not in existing:
            op.add_column(table, sa.Column(name, datatype, nullable=True))


def downgrade() -> None:
    """Refuse to discard hybrid/RRF provenance once it has been recorded."""
    bind = op.get_bind()
    table = owned_table_name("retrieval_results")
    existing = _columns(bind, table)
    present = tuple(name for name, _datatype in _COLUMNS if name in existing)
    if present:
        predicate = " OR ".join(f"{name} IS NOT NULL" for name in present)
        if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1")).first() is not None:
            raise RuntimeError("cannot downgrade while hybrid retrieval provenance exists")
    if _OFFPAGE_LEGACY_COLUMN in existing and "TEXT" in _column_type(bind, table, _OFFPAGE_LEGACY_COLUMN):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE CHAR_LENGTH({_OFFPAGE_LEGACY_COLUMN}) > 255 LIMIT 1")
        ).first() is not None:
            raise RuntimeError("cannot downgrade while retrieval document IDs exceed legacy bound")
    for name in reversed(present):
        _drop_column_reclaiming_row_size(bind, table, name)
    if _OFFPAGE_LEGACY_COLUMN in existing and "TEXT" in _column_type(bind, table, _OFFPAGE_LEGACY_COLUMN):
        op.alter_column(
            table,
            _OFFPAGE_LEGACY_COLUMN,
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            existing_nullable=True,
        )
