"""Mirrors active ownership filtering in `scr/DB/alembic_ownership.py`.

Renamed from `scr/DB/migration.py`: the module is not a competing migrator
but the ownership guard Alembic runs through.  `scr/DB/migration.py` remains
as a re-export shim for 21 applied revisions; `test/scr/DB/test_migration.py`
holds that shim's contract.
"""
from __future__ import annotations

import sqlalchemy as sa
import pytest

from scr.DB.external_user import ERP_USER_NAME, external_user_table, is_external_erp_table
from scr.DB.alembic_ownership import (
    ACTIVE_OWNED_TABLES,
    BROWSER_AUTH_OWNED_TABLES,
    CHECKPOINT_OWNED_TABLES,
    RETIREMENT_OWNED_TABLES,
    CLEAR_REFERENCE,
    HISTORICAL_OWNED_TABLES,
    ACTIVE_IDENTITY_COLUMNS as IDENTITY_COLUMNS,
    LIBRARY_OWNED_TABLES,
    PURGE_ROW,
    RETAIN_ROW,
    RETIRED_TRACE_TABLES,
    active_metadata,
    owned_table_name,
    purge_retired_identity,
    suppress_external_erp_foreign_keys,
)
import scr.DB.models.browser_session  # Register new owned auth metadata explicitly.
import scr.DB.models.raven_inbox_cursor  # noqa: F401  WS2: the inbox cursor, registered explicitly too.
import scr.DB.models.mobile_assistant_turn  # noqa: F401  WS3: the mobile turns, registered explicitly too.
import scr.DB.models.student_feedback_event  # noqa: F401
# Match Alembic's explicit registration rather than another test's import order.
import scr.DB.models.checkpoint_ownership  # noqa: F401
import scr.DB.models.private_upload_reservation  # noqa: F401
import scr.DB.models.question_image_reservation  # noqa: F401
import scr.DB.models.retirement_raven_manifest  # noqa: F401
import scr.DB.models.retirement_semantic_receipt  # noqa: F401
import scr.DB.models.retirement_checkpoint_receipt  # noqa: F401
import scr.DB.models.retirement_sql_receipt  # noqa: F401
import scr.DB.models.retirement_trace  # noqa: F401
from scr.DB.models import Base
from scr.DB.models.base import UTC_DATETIME


def test_active_database_scope_has_only_retained_native_tables() -> None:
    assert ACTIVE_OWNED_TABLES == {
        "rag_chat_jobs", "user_memory_facts", "message_feedback", "rag_student_feedback_events", "rag_student_feedback_gate",
        "retrieval_results", *LIBRARY_OWNED_TABLES, *BROWSER_AUTH_OWNED_TABLES, "rag_raven_inbox_cursors",
        "rag_mobile_assistant_turns", *CHECKPOINT_OWNED_TABLES, *RETIREMENT_OWNED_TABLES,
    }
    assert LIBRARY_OWNED_TABLES == {
        "rag_library_nodes", "rag_library_resources", "rag_library_versions",
        "rag_library_jobs", "rag_library_search_leases", "rag_library_resource_key_aliases",
    }
    assert {"chats", "messages"} <= HISTORICAL_OWNED_TABLES
    assert {"chats", "messages"}.isdisjoint(ACTIVE_OWNED_TABLES)
    # M8.2: the pure logging tables are retired from the active scope, but a
    # revision (and the downgrade of 20261016) may still name them.
    assert RETIRED_TRACE_TABLES == {"model_runs", "chat_events", "training_examples", "rag_library_audit"}
    assert RETIRED_TRACE_TABLES.isdisjoint(ACTIVE_OWNED_TABLES)
    assert {owned_table_name(name) for name in RETIRED_TRACE_TABLES} == RETIRED_TRACE_TABLES


def test_owned_table_name_rejects_erp_tables() -> None:
    with pytest.raises(RuntimeError, match="do not own table"):
        owned_table_name("tabUser")


# ---------------------------------------------------------------------------
# The identity boundary
# ---------------------------------------------------------------------------


def test_no_owned_table_references_any_erp_table_and_the_full_schema_needs_no_erp_object() -> None:
    """The acceptance criterion for the database separation, stated as code.

    Two things are proved together, because either alone is misleading.  First,
    that no foreign key anywhere in the ORM metadata -- active tables and the
    retired projections both -- points at a ``tab*`` table.  Second, that
    building the *entire* schema from that metadata needs no ERP object at all:
    the create runs against an empty SQLite database where ``tabUser`` does not
    exist and cannot be created by this package, and it must still succeed.

    SQLite is the right engine for the second half despite not enforcing
    foreign keys, because what is under test is whether DDL *resolves*: an
    unresolvable foreign-key target raises ``NoReferencedTableError`` at
    compile time on every dialect, long before any row is written.
    """

    offending = [
        (table.name, fk.parent.name, fk.target_fullname)
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
        if is_external_erp_table(fk.target_fullname.split(".")[0])
    ]
    assert offending == []

    engine = sa.create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with engine.connect() as connection:
            created = set(sa.inspect(connection).get_table_names())
    finally:
        engine.dispose()
    assert ACTIVE_OWNED_TABLES <= created
    assert not any(name.startswith("tab") for name in created)
    # The ERP reference table is reachable as a declaration and is still not
    # part of what this package creates.
    assert external_user_table.name not in created
    assert external_user_table.metadata is not Base.metadata


def test_every_identity_column_in_the_schema_is_registered_with_a_retention_rule() -> None:
    """A new identity column must not be able to escape the retention sweep.

    ``IDENTITY_COLUMNS`` is the only thing that knows which columns hold an
    API-resolved identity now that no foreign key marks them.  If a model adds
    one and nobody registers it, the sweep silently skips it and the row
    becomes an orphan no mechanism can find -- exactly the failure the explicit
    sweep exists to prevent.  The identity columns are recognised structurally,
    by the declared key type, not by a name convention.
    """

    dialect = sa.dialects.mysql.dialect()
    identity_type = str(ERP_USER_NAME.compile(dialect=dialect))
    assert identity_type == "VARCHAR(140) COLLATE utf8mb4_unicode_ci"
    discovered: set[tuple[str, str]] = set()
    for name in sorted(ACTIVE_OWNED_TABLES):
        for column in Base.metadata.tables[name].columns:
            try:
                compiled = str(column.type.compile(dialect=dialect))
            except sa.exc.CompileError:  # pragma: no cover - no such column today
                continue
            if compiled == identity_type:
                discovered.add((name, column.name))

    registered = {(table, column) for table, column, _rule in IDENTITY_COLUMNS}
    assert registered == discovered, (
        "identity columns present in the schema but unregistered: "
        f"{sorted(discovered - registered)}; registered but absent: "
        f"{sorted(registered - discovered)}"
    )
    # WS3 adds the mobile turns' owner (PURGE_ROW, like the student's jobs).
    assert len(IDENTITY_COLUMNS) == 17
    assert {rule for _t, _c, rule in IDENTITY_COLUMNS} == {PURGE_ROW, CLEAR_REFERENCE, RETAIN_ROW}
    # Browser auth adds two owned PURGE_ROW identities without ERP FKs.
    # The rules the dropped ERP foreign keys encoded (9 CASCADE, 2 SET NULL,
    # 3 RESTRICT), less the five on the trace tables dropped in M8.2
    # (3 CASCADE: training_examples, chat_events, model_runs; 1 SET NULL:
    # training_examples.reviewer_user_id; 1 RESTRICT: rag_library_audit).
    counts = {rule: sum(1 for _t, _c, r in IDENTITY_COLUMNS if r == rule) for rule in (PURGE_ROW, CLEAR_REFERENCE, RETAIN_ROW)}
    assert counts == {PURGE_ROW: 9, CLEAR_REFERENCE: 1, RETAIN_ROW: 7}
    assert {table for table, _c, _r in IDENTITY_COLUMNS}.isdisjoint(RETIRED_TRACE_TABLES)
    assert {table for table, _c, _r in IDENTITY_COLUMNS} <= ACTIVE_OWNED_TABLES


def test_purge_rejects_an_empty_identity_rather_than_sweeping_every_row() -> None:
    """The one input that would delete the whole table if it were accepted."""

    for value in ("", "   ", None, 0):
        with pytest.raises(ValueError, match="non-empty identifier"):
            purge_retired_identity(object(), value)  # type: ignore[arg-type]


def test_active_metadata_no_longer_carries_the_erp_table() -> None:
    target = active_metadata(Base.metadata)
    assert not any(name.startswith("tab") for name in target.tables)
    assert set(target.tables) == set(ACTIVE_OWNED_TABLES)


# ---------------------------------------------------------------------------
# Replaying the applied revisions against a standalone database
# ---------------------------------------------------------------------------


def _erp_fk_table() -> sa.Table:
    """A table shaped exactly like the applied revisions' hard-coded target."""

    metadata = sa.MetaData()
    return sa.Table(
        "historical",
        metadata,
        sa.Column("user_id", sa.String(140)),
        sa.ForeignKeyConstraint(["user_id"], ["tabUser.name"], ondelete="CASCADE"),
    )


def test_the_replay_shim_omits_only_erp_foreign_keys_and_restores_itself() -> None:
    """Applied revisions must replay; our own foreign keys must survive intact.

    The shim exists because revisions up to ``20261012`` hard-code
    ``["tabUser.name"]`` and an applied revision is never edited.  Three
    properties matter and all three are asserted here: without the shim that
    DDL cannot even compile (so the shim is load-bearing, not decorative), with
    it the ERP constraint is omitted while a foreign key between two of our own
    tables is emitted unchanged, and afterwards both patched functions are the
    originals again -- it is scoped to a migration run, not a global change.
    """

    dialect = sa.dialects.mysql.dialect()
    metadata = sa.MetaData()
    parent = sa.Table("rag_library_resources", metadata, sa.Column("id", sa.Integer, primary_key=True))
    child = sa.Table(
        "rag_library_versions",
        metadata,
        sa.Column("resource_id", sa.Integer, sa.ForeignKey(parent.c.id, ondelete="CASCADE")),
        sa.Column("approved_at", UTC_DATETIME),
    )

    from alembic.ddl.impl import DefaultImpl
    from sqlalchemy.sql.compiler import DDLCompiler

    before_visit = DDLCompiler.visit_foreign_key_constraint
    before_add = DefaultImpl.add_constraint

    with pytest.raises(sa.exc.NoReferencedTableError):
        str(sa.schema.CreateTable(_erp_fk_table()).compile(dialect=dialect))

    restore = suppress_external_erp_foreign_keys()
    try:
        erp_ddl = str(sa.schema.CreateTable(_erp_fk_table()).compile(dialect=dialect))
        owned_ddl = str(sa.schema.CreateTable(child).compile(dialect=dialect))
    finally:
        restore()

    assert "FOREIGN KEY" not in erp_ddl
    assert "user_id VARCHAR(140)" in erp_ddl
    assert "FOREIGN KEY(resource_id) REFERENCES rag_library_resources (id) ON DELETE CASCADE" in owned_ddl

    assert DDLCompiler.visit_foreign_key_constraint is before_visit
    assert DefaultImpl.add_constraint is before_add
    with pytest.raises(sa.exc.NoReferencedTableError):
        str(sa.schema.CreateTable(_erp_fk_table()).compile(dialect=dialect))
