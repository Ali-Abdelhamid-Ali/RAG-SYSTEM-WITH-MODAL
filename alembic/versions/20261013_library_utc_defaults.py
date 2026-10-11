"""Make every RAG-library timestamp default UTC with microsecond precision.

``20261005_rag_library_core`` created eight timestamp columns across six
``rag_library_*`` tables with ``server_default=CURRENT_TIMESTAMP``.  On MariaDB
that expression is evaluated in the *session* time zone and, without an
explicit fractional-second precision, truncates to whole seconds.  The ORM
models use ``UTC_TIMESTAMP(6)`` (``scr/DB/models/base.py``), so any insert that
bypasses the Python-side default -- a handwritten statement, a bulk load, a
future revision's backfill -- wrote a truncated local timestamp into a column
that the application reads back as naive UTC with microseconds.

That revision also declared its type as
``sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql")``:
the variant is registered for ``"mysql"`` only, and ``timezone=True``
contradicts the models' ``timezone=False``.  Today ``scr/DB/config.py`` forces
the ``mysql+pymysql`` driver, so the variant still applies; the moment a URL
names ``mariadb+pymysql`` the dialect is ``"mariadb"``, the variant no longer
matches, and new columns would be created at precision 0.  This revision
therefore also restates each column's type explicitly as ``DATETIME(6)``, which
is a no-op against a correctly created schema and a repair against any schema
created through a ``"mariadb"``-named dialect.

Existing rows are deliberately **not** rewritten.  A row written through the
Python default already holds UTC; a row written through the old server default
holds the server session's local time, and the two are indistinguishable after
the fact.  Shifting every value by a guessed offset would corrupt the correct
majority to repair an unknown minority.  Deployments whose MariaDB session time
zone is UTC -- the documented isolated configuration -- have no divergence at
all; any other deployment must reconcile from its own backup.

Only ``rag_library_*`` tables are touched.  Raven, ERP/Frappe, and the retired
chat projections stay outside this revision's authority.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.migration import owned_table_name

revision = "20261013_library_utc_default"
down_revision = "20261012_library_multicourse"
branch_labels = None
depends_on = None


# Registered for both dialect names, unlike the revision this repairs, and
# without ``timezone=True`` so it matches ``scr.DB.models.base.UTC_DATETIME``.
_UTC = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")
_UTC_NOW = sa.text("UTC_TIMESTAMP(6)")
# The previous, defective expression.  It is restored verbatim on downgrade so
# the schema can return to the exact shape ``20261005`` produced.
_SESSION_NOW = sa.text("CURRENT_TIMESTAMP")

# ``table -> columns`` whose server default must be UTC with microseconds.
# Every one of these is NOT NULL and carries a creation-time default.
_DEFAULTED_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (owned_table_name("rag_library_nodes"), ("imported_at",)),
    (owned_table_name("rag_library_resources"), ("created_at", "updated_at")),
    (owned_table_name("rag_library_versions"), ("created_at",)),
    (owned_table_name("rag_library_jobs"), ("available_at", "created_at")),
    (owned_table_name("rag_library_audit"), ("occurred_at",)),
    (owned_table_name("rag_library_search_leases"), ("created_at",)),
)

# Timestamps in the same tables that have no server default and must not
# acquire one.  Their declared precision is restated for the same
# ``"mariadb"``-dialect reason as above, and their nullability is restated
# exactly as ``20261005`` created it -- a ``MODIFY`` that omitted it would
# silently change it.
_PLAIN_COLUMNS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    (
        owned_table_name("rag_library_versions"),
        ("index_verified_at", "original_deleted_at", "approved_at"),
        True,
    ),
    (owned_table_name("rag_library_jobs"), ("lease_expires_at", "completed_at"), True),
    # NOT NULL, supplied by the caller for every lease: never defaulted.
    (owned_table_name("rag_library_search_leases"), ("expires_at",), False),
)


def _is_mariadb(bind) -> bool:
    """Only MariaDB has a session-time-zone ``CURRENT_TIMESTAMP`` to repair."""

    return bind.dialect.name in {"mysql", "mariadb"}


def _existing_columns(bind, table: str) -> dict[str, dict]:
    return {column["name"]: column for column in sa.inspect(bind).get_columns(table)}


def _retype(table: str, column: str, *, nullable: bool, server_default) -> None:
    op.alter_column(
        table,
        column,
        existing_type=_UTC,
        type_=mysql.DATETIME(fsp=6),
        existing_nullable=nullable,
        nullable=nullable,
        server_default=server_default,
        existing_server_default=None,
    )


def _apply(bind, *, default_expression) -> None:
    inspector_tables = set(sa.inspect(bind).get_table_names())
    for table, columns in _DEFAULTED_COLUMNS:
        if table not in inspector_tables:
            continue
        present = _existing_columns(bind, table)
        for column in columns:
            if column in present:
                _retype(table, column, nullable=False, server_default=default_expression)
    for table, columns, nullable in _PLAIN_COLUMNS:
        if table not in inspector_tables:
            continue
        present = _existing_columns(bind, table)
        for column in columns:
            if column in present:
                # ``server_default=None`` drops nothing here: these columns were
                # created without one and must stay without one.
                _retype(table, column, nullable=nullable, server_default=None)


def upgrade() -> None:
    bind = op.get_bind()
    if not _is_mariadb(bind):
        # SQLite fixtures build these tables from the ORM models, which already
        # carry the portable ``utc_timestamp()`` default.  There is nothing to
        # repair and SQLite cannot alter a column default in place.
        return
    _apply(bind, default_expression=_UTC_NOW)


def downgrade() -> None:
    bind = op.get_bind()
    if not _is_mariadb(bind):
        return
    _apply(bind, default_expression=_SESSION_NOW)
