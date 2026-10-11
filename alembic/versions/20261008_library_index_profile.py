"""Pin each durable library version to a server-owned index profile.

Why the downgrade can rebuild the table
---------------------------------------
MariaDB performs ``DROP COLUMN`` with ``ALGORITHM=INSTANT`` by default, which
does not reclaim the dropped column's space: InnoDB keeps one metadata slot
per instantly-dropped column, and every such slot counts against the
clustered index's ``8126``-byte row-size budget until the table is physically
rebuilt.  Each ``upgrade``/``downgrade`` pair of this revision therefore
permanently consumes a slot, and the budget is shared by every column
``rag_library_versions`` has ever dropped.

Measured on the pinned server (MariaDB 11.8.9) against ``rag_library_versions``
at ``head``, starting from a freshly rebuilt table: the instant ``ADD``/``DROP``
pair succeeds 352 times and the **353rd** ``DROP COLUMN`` fails with
``1118 ER_TOO_BIG_ROWSIZE``.  The count is identical for a ``TEXT`` scratch
column and for a ``VARCHAR(1000)`` one, which is what identifies the cost as a
fixed per-column metadata slot rather than the dropped column's declared
width -- so the narrowness of ``index_profile`` (``VARCHAR(16)``) buys nothing.
At that brink the pristine downgrade aborted with ``1118`` and left the version
table stranded on this revision.  A single ``ALTER TABLE rag_library_versions
FORCE`` -- a null rebuild that changes no column, index, constraint or row --
reclaims every accumulated slot and the same ``DROP`` then succeeds.

This is a property of MariaDB's instant DDL, not of this revision, and it
applies to any deployment that upgrades and downgrades it repeatedly.

Why the rebuild is conditional, and not simply always issued
------------------------------------------------------------
A rebuild is ``O(table size)`` and holds the table, so issuing one
unconditionally would charge every rollback for a condition that needs 352
previous rollbacks to arise.  It is equally wrong to guess a threshold:
``information_schema.INNODB_SYS_TABLES.N_COLS``, ``INNODB_SYS_COLUMNS`` and
``INNODB_SYS_FIELDS`` were each measured and none of them moves when a column
is instantly dropped, so no cheap precondition exists to test.

What does exist is the failure itself, which is precise, local and
non-destructive: the ``DROP`` either works or raises ``1118`` having changed
nothing.  So the drop is attempted at its normal instant cost and the rebuild
is paid **only** on the cycle that actually fails.  352 of every 353 cycles pay
nothing.

Operational note (not solved by this revision)
----------------------------------------------
The row-size budget is shared across the whole table, so a *forward*
``ADD COLUMN`` on ``rag_library_versions`` in a later revision can fail with
the same ``1118`` because of slots left behind by earlier downgrades, with no
downgrade in the failing run at all.  That cannot be fixed from inside this
revision.  If any migration on this table reports ``1118``, the remedy is one
``ALTER TABLE rag_library_versions FORCE`` before re-running it.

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


revision = "20261008_library_index_profile"
down_revision = "20261007_answer_decision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    table = owned_table_name("rag_library_versions")
    columns = {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}
    if "index_profile" not in columns:
        op.add_column(
            table,
            sa.Column("index_profile", sa.String(length=16), nullable=False, server_default=sa.text("'dense-v1'")),
        )


def downgrade() -> None:
    bind = op.get_bind()
    table = owned_table_name("rag_library_versions")
    columns = {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}
    if "index_profile" not in columns:
        return
    # A hybrid profile cannot be represented by the prior schema.  Dense rows
    # retain the old behavior and can roll back safely.
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE index_profile <> 'dense-v1' LIMIT 1")).first() is not None:
        raise RuntimeError("cannot downgrade while non-dense library index profiles exist")
    _drop_column_reclaiming_row_size(bind, table, "index_profile")
