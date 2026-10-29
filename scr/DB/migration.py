"""Backward-compatible re-export of :mod:`scr.DB.alembic_ownership`.

The module was renamed because its old name said the wrong thing.  It is not a
competing migrator -- Alembic is the only migrator -- it is the *ownership
guard* Alembic runs through: the owned-table sets, the two autogenerate
guards, the external-ERP foreign-key suppression shim, and the
``IDENTITY_COLUMNS`` registry with ``purge_retired_identity``, which is the
explicit replacement for the 14 foreign keys into the university's ``tabUser``
table that were removed.  ``alembic_ownership.py`` names that.

Why this shim exists instead of rewriting the imports
-----------------------------------------------------
``from scr.DB.migration import owned_table_name`` appears in **21 Alembic
revision files**, every one of them applied history.  A revision that has run
against a database must keep meaning what it meant when it ran; editing one
rewrites the past rather than the present, and ``alembic/env.py`` exists
precisely so applied revisions never have to be touched when the code around
them moves.  Ten of those 21 files are also untracked in git and exist only on
this disk, so a bad edit there is unrecoverable.

Re-exporting is therefore the smaller and safer change in both directions: it
leaves applied history byte-identical, and it leaves the other importers --
``alembic/env.py``, ``scr/stores/access/identity_retirement.py`` and four test
modules -- working unchanged.  The shim re-exports; it never redefines.  There
is exactly one implementation, in ``alembic_ownership.py``, and
``test/scr/DB/test_migration.py`` asserts that every name here is the *same
object* as the one there, so the two can never diverge into two sources of
truth.

New code should import from ``scr.DB.alembic_ownership``.

The row-size recovery is re-exported here too
---------------------------------------------
``ER_TOO_BIG_ROWSIZE``, ``is_row_size_error`` and
``drop_column_reclaiming_row_size`` are implemented in
``alembic_ownership.py`` and re-exported here for the same reason as
``owned_table_name``: the four revisions that need them -- ``20261007``,
``20261008``, ``20261009`` and ``20261011`` -- already import from this
module, so routing the recovery through the same statement adds no new
import path to applied history.  As everywhere else here, the shim
re-exports and never redefines.
"""

from __future__ import annotations

from .alembic_ownership import (
    ACTIVE_OWNED_TABLES,
    CLEAR_REFERENCE,
    ER_TOO_BIG_ROWSIZE,
    HISTORICAL_OWNED_TABLES,
    IDENTITY_COLUMNS,
    ACTIVE_IDENTITY_COLUMNS,
    BROWSER_AUTH_OWNED_TABLES,
    LIBRARY_OWNED_TABLES,
    MOBILE_ASSISTANT_IDENTITY_COLUMNS,
    MOBILE_ASSISTANT_OWNED_TABLES,
    OWNED_TABLES,
    PURGE_ROW,
    RAVEN_INBOX_OWNED_TABLES,
    RETAIN_ROW,
    RETIRED_TRACE_TABLES,
    active_metadata,
    drop_column_reclaiming_row_size,
    external_user_table,
    include_name,
    include_object,
    is_row_size_error,
    owned_table_name,
    purge_retired_identity,
    suppress_external_erp_foreign_keys,
)

__all__ = [
    "ACTIVE_OWNED_TABLES", "CLEAR_REFERENCE", "ER_TOO_BIG_ROWSIZE",
    "HISTORICAL_OWNED_TABLES", "IDENTITY_COLUMNS", "ACTIVE_IDENTITY_COLUMNS", "BROWSER_AUTH_OWNED_TABLES", "LIBRARY_OWNED_TABLES",
    "RAVEN_INBOX_OWNED_TABLES", "MOBILE_ASSISTANT_OWNED_TABLES", "MOBILE_ASSISTANT_IDENTITY_COLUMNS",
    "OWNED_TABLES", "PURGE_ROW", "RETAIN_ROW", "RETIRED_TRACE_TABLES", "active_metadata",
    "drop_column_reclaiming_row_size", "external_user_table", "include_name",
    "include_object", "is_row_size_error", "owned_table_name",
    "purge_retired_identity", "suppress_external_erp_foreign_keys",
]
