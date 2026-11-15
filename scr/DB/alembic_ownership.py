"""Table ownership, the identity boundary, and the autogenerate guards.

Declared deployment condition -- RAG owns its own standalone database
---------------------------------------------------------------------
This reverses the condition previously declared in this docstring and in
``alembic/env.py``.  Those documents stated that the assistant schema is a
tenant of the ERP database, that nothing could be created without the Frappe
schema present, and that offline migrations were therefore impossible.  None
of that is true any more, and the repository must not contain both claims.

The condition now is:

* The assistant schema lives in **our** database.  ``alembic upgrade head``
  succeeds against an empty MariaDB schema with **no** ``tab*`` table present.
* **No owned table has a foreign key to any ERP table.**  Identity is stored
  locally, in a column whose width and collation stay byte-compatible with
  Frappe's ``tabUser.name`` (``scr/DB/external_user.py``) so no value has to be
  re-keyed, and it is *resolved* through our API by the Raven anti-corruption
  layer in ``scr/integrations/`` before any write reaches this package.
* Offline (``--sql``) migrations are supported by ``alembic/env.py``.  Some
  already-applied revisions introspect the live schema and so cannot be
  rendered offline from ``base``; that is a property of those revisions, not a
  refusal by ``env.py``.

Why the coupling had to go
--------------------------
Fourteen foreign keys across ten active tables pointed at ``tabUser.name``.
Nine were ``ON DELETE CASCADE``, two ``SET NULL`` -- and **three were
``RESTRICT``**.  A ``RESTRICT`` foreign key from our table into the
university's user table means our rows could *refuse* the university's own
``DELETE`` of its own user.  The project's standing rule is that nothing in
the university's data, server, backend or database may be modified; a
constraint that changes what their ``DELETE`` does is exactly such a
modification, and it was being installed by our migrations.

What replaces the cascade
-------------------------
Nothing in the codebase ever relied on the cascade deliberately: there is no
user-deletion handler, no erasure endpoint, and no retention job.  The cascade
was an *implicit* side effect -- when the university deleted a user, our rows
disappeared with no record and no code anyone could point to.  Replacing it
with an equally invisible orphan-row condition would be worse, so the
replacement is explicit and testable:

``ACTIVE_IDENTITY_COLUMNS`` is the registry of every active identity column,
and ``purge_retired_identity`` is the one mechanism that acts on a retirement.
It reproduces, in our own database and under our own control, exactly the three
rules the foreign keys used to encode:

* former ``CASCADE`` columns -> the rows are **deleted**;
* former ``SET NULL`` columns -> the reference is **cleared**, the row kept;
* former ``RESTRICT`` columns -> the rows are **deliberately retained**, and
  counted in the return value.  ``RESTRICT`` meant "this must never be lost":
  library provenance and the audit trail.  They are now retained *and
  reported*, instead of blocking somebody else's delete.

Nothing calls ``purge_retired_identity`` automatically.  It is driven by an
operator or a scheduled task once the identity has been confirmed retired
through our API -- never inferred from the absence of a row in a database we
do not read.

Table prefixes: deliberately unchanged
--------------------------------------
Three of the nine active tables carry no ``rag_`` prefix.  That was a real
hazard while they shared a namespace with ``tab*`` tables, and it is the first
thing to reconsider now that the namespace is ours.  The decision is to leave
the names alone:

* The hazard was collision inside a shared database.  We own the database; the
  namespace contains our nine tables, ``rag_alembic_version``, and nothing
  else.
* What actually prevents this package from touching a foreign table is
  ``owned_table_name`` plus the two autogenerate guards below -- not the
  spelling of a name.  A prefix would add no enforcement.
* The rename is strictly riskier than the problem it solves.  The names are
  load-bearing in places this package does not own: trigger bodies in applied
  revisions, ``_REQUIRED_NATIVE_SCHEMA`` in ``scr/integrations``,
  ``REQUIRED_COLUMNS``/``TRIGGERS``/``REQUIRED_INDEXES`` in
  ``tools/verify_chat_schema_postflight.py``, and
  ``OWNED_NATIVE_TABLES_IN_DELETE_ORDER`` in ``test/conftest.py``.  A rename
  needs all of those plus a data migration, to buy a property we already have.

If the project ever again co-tenants a database, the prefix becomes warranted
again -- and at that point it is a rename plus a data migration, decided on
its own, not folded into this separation.
"""

from __future__ import annotations

from typing import Any, Callable

from sqlalchemy import MetaData, text
from sqlalchemy.exc import OperationalError

from .external_user import external_user_table, is_external_erp_table


HISTORICAL_OWNED_TABLES = frozenset({
    "chats", "messages", "rag_chat_jobs", "user_memory_facts", "model_runs", "chat_events",
    "message_feedback", "retrieval_results", "training_examples", "rag_student_feedback_events", "rag_student_feedback_gate",
})

# Historical revisions must retain authority to create and then retire the
# projection tables on a fresh database.  Active metadata and autogenerate,
# however, must not propose recreating projections after the cutover.
# M8.2 (2026-10-12), the owner's decision to keep only product data in the
# database: the four pure logging tables were dropped by
# ``20261016_drop_trace_tables``.  Model calls, UI events, training drafts and
# library audit are traced to LangSmith / structured logs instead.
# Historical revisions (and that revision's downgrade) still create them, so
# ``owned_table_name`` keeps authority over them; active metadata and
# autogenerate do not.
RETIRED_TRACE_TABLES = frozenset({"model_runs", "chat_events", "training_examples", "rag_library_audit"})
ACTIVE_OWNED_TABLES = HISTORICAL_OWNED_TABLES - {"chats", "messages"} - RETIRED_TRACE_TABLES
LIBRARY_OWNED_TABLES = frozenset({
    "rag_library_nodes", "rag_library_resources", "rag_library_versions",
    "rag_library_jobs", "rag_library_search_leases",
    # B3 (``20261109_private_content_key``): a private file's other staging keys.
    "rag_library_resource_key_aliases",
})
BROWSER_AUTH_OWNED_TABLES = frozenset({
    "rag_browser_auth_transactions", "rag_browser_auth_identities", "rag_browser_auth_families",
    "rag_browser_auth_refresh", "rag_browser_auth_access", "rag_browser_auth_gate",
})
# WS2 (2026-10-29, ``20261022_raven_inbox_cursor``): the Raven inbox poller's
# cursor and lease.  Operational state only: no identity, no student text.
RAVEN_INBOX_OWNED_TABLES = frozenset({"rag_raven_inbox_cursors"})
# WS3 (2026-10-29, ``20261023_mobile_assistant_turns``): one row per question
# asked through the mobile API (its ``request_id`` and LMS course/lesson); the
# question and answer stay in ``rag_chat_jobs``.
MOBILE_ASSISTANT_OWNED_TABLES = frozenset({"rag_mobile_assistant_turns"})
CHECKPOINT_OWNED_TABLES = frozenset({"rag_checkpoint_ownership"})
RETIREMENT_OWNED_TABLES = frozenset({"rag_retirement_trace_provider_inventory", "rag_retirement_trace_inventory", "rag_retirement_trace_receipts", "rag_retirement_trace_scope_receipts", "rag_identity_retirement_operations", "rag_identity_retirement_subjects", "rag_retirement_semantic_receipts", "rag_private_upload_reservations", "rag_mobile_image_reservations", "rag_retirement_checkpoint_receipts", "rag_retirement_cache_drains", "rag_retirement_sql_receipts", "rag_retirement_raven_manifest", "rag_retirement_raven_receipts"})
RETIREMENT_OWNED_TABLES = RETIREMENT_OWNED_TABLES | {'rag_retirement_completions'}
ACTIVE_OWNED_TABLES = (
    ACTIVE_OWNED_TABLES | LIBRARY_OWNED_TABLES | BROWSER_AUTH_OWNED_TABLES | RAVEN_INBOX_OWNED_TABLES
    | MOBILE_ASSISTANT_OWNED_TABLES | CHECKPOINT_OWNED_TABLES | RETIREMENT_OWNED_TABLES
)
# Compatibility name for historical tests and handwritten revisions.  It must
# not be used as the active autogenerate filter.
OWNED_TABLES = HISTORICAL_OWNED_TABLES


# ---------------------------------------------------------------------------
# The identity boundary
# ---------------------------------------------------------------------------

# What the dropped foreign key's ``ON DELETE`` rule did, now as an explicit
# retention decision this package makes for itself.
PURGE_ROW = "purge_row"            # was ON DELETE CASCADE
CLEAR_REFERENCE = "clear_reference"  # was ON DELETE SET NULL
RETAIN_ROW = "retain_row"          # was ON DELETE RESTRICT

# Every column in the active schema that stores an API-resolved identity, with
# the rule that applies when that identity is retired.  Ordered so that a purge
# deletes referencing rows before referenced ones; the remaining foreign keys
# *between our own tables* are still enforced.
#
# This registry is asserted complete against ``Base.metadata`` by
# ``test/scr/DB/test_alembic_ownership.py`` -- a new identity column that is
# not listed
# here fails that test rather than silently escaping the sweep.
#
# M8.2 (2026-10-12) removed the rows of the four dropped trace tables
# (``training_examples`` x2, ``chat_events``, ``model_runs`` and the retained
# ``rag_library_audit.actor_user_id``): there is nothing left in them to purge
# or retain.  What a retirement cannot reach is the traced copy in LangSmith,
# which is outside this database (see ``scr/stores/access/identity_retirement.py``).
# Frozen input of applied revision 20261014. Later tables belong only in the
# active registry below; reflecting them here breaks a fresh historical upgrade.
IDENTITY_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("retrieval_results", "raven_owner_user_id", PURGE_ROW),
    ("message_feedback", "raven_owner_user_id", PURGE_ROW),
    ("rag_chat_jobs", "owner_user_id", PURGE_ROW),
    ("user_memory_facts", "user_id", PURGE_ROW),
    ("user_memory_facts", "approved_by_user_id", PURGE_ROW),
    ("rag_library_versions", "approved_by_user_id", CLEAR_REFERENCE),
    ("rag_library_resources", "owner_user_id", PURGE_ROW),
    # ``RESTRICT`` before the separation: library provenance must survive the
    # retirement of the identity that created it.
    ("rag_library_resources", "created_by_user_id", RETAIN_ROW),
    ("rag_library_versions", "created_by_user_id", RETAIN_ROW),
)


# Frozen input of applied migration 20261014: adding later tables here would
# make a clean migration reflect tables that do not exist at that revision.
BROWSER_AUTH_IDENTITY_COLUMNS = (
    ("rag_browser_auth_families", "owner_user_id", PURGE_ROW),
    ("rag_browser_auth_identities", "owner_user_id", PURGE_ROW),
)
# WS3 (2026-10-29): a retired student's mobile turns go with the identity, like
# their jobs (``rag_chat_jobs.owner_user_id`` is ``PURGE_ROW`` too).
MOBILE_ASSISTANT_IDENTITY_COLUMNS = (
    ("rag_mobile_assistant_turns", "owner_user_id", PURGE_ROW),
)
# Current retirement evidence did not exist at the 20261014 revision.
_RETIREMENT_IDENTITY_COLUMNS = (
    ("rag_checkpoint_ownership", "owner_user_id", RETAIN_ROW),
    ("rag_identity_retirement_operations", "owner_user_id", RETAIN_ROW),
    ("rag_identity_retirement_subjects", "owner_user_id", RETAIN_ROW),
    ("rag_private_upload_reservations", "owner_user_id", RETAIN_ROW),
    ("rag_mobile_image_reservations", "owner_user_id", RETAIN_ROW),
)
ACTIVE_IDENTITY_COLUMNS = (
    BROWSER_AUTH_IDENTITY_COLUMNS + IDENTITY_COLUMNS + MOBILE_ASSISTANT_IDENTITY_COLUMNS
    + _RETIREMENT_IDENTITY_COLUMNS
)


def purge_retired_identity(connection, user_id: str) -> dict[str, int]:
    """Apply this package's retention rules for one retired identity.

    This is the explicit replacement for the ``tabUser`` cascade.  It is never
    triggered by the absence of a row in a database we do not read: the caller
    must already have confirmed through our API that the identity is retired.

    Returns ``{"<table>.<column>": rows_affected}`` for every rule that moved
    rows, plus a ``retained.<table>.<column>`` entry for every row the project
    deliberately keeps.  A caller that logs this mapping has the audit record
    the silent cascade never produced.
    """

    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("a retired identity must be a non-empty identifier")

    report: dict[str, int] = {}
    for table, column, rule in ACTIVE_IDENTITY_COLUMNS:
        if table not in ACTIVE_OWNED_TABLES:
            raise RuntimeError(f"RAG migrations do not own table {table!r}")
        if rule == RETAIN_ROW:
            retained = connection.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE {column} = :user_id"),
                {"user_id": user_id},
            ).scalar_one()
            if retained:
                report[f"retained.{table}.{column}"] = int(retained)
            continue
        statement = (
            f"DELETE FROM {table} WHERE {column} = :user_id"
            if rule == PURGE_ROW
            else f"UPDATE {table} SET {column} = NULL WHERE {column} = :user_id"
        )
        affected = connection.execute(text(statement), {"user_id": user_id}).rowcount
        if affected:
            report[f"{table}.{column}"] = int(affected)
    return report


def owned_table_name(name: str) -> str:
    """Fail closed when a handwritten migration names a non-RAG table.

    Alembic's autogenerate filters narrow reflected objects, but they cannot
    constrain arbitrary SQL in a handwritten revision. Revisions use this
    helper for every table operation they own.
    """

    if name not in (
        HISTORICAL_OWNED_TABLES | LIBRARY_OWNED_TABLES | BROWSER_AUTH_OWNED_TABLES | RAVEN_INBOX_OWNED_TABLES
        | MOBILE_ASSISTANT_OWNED_TABLES | CHECKPOINT_OWNED_TABLES | RETIREMENT_OWNED_TABLES | RETIRED_TRACE_TABLES
    ):
        raise RuntimeError(f"RAG migrations do not own table {name!r}")
    return name


def include_name(name: str | None, type_: str, parent_names: dict[str, str]) -> bool:
    """Prevent reflection of ERP tables and their dependent objects."""

    if type_ == "table":
        return name in ACTIVE_OWNED_TABLES
    table_name = parent_names.get("table_name")
    return table_name is None or table_name in ACTIVE_OWNED_TABLES


def include_object(
    object_: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Second autogenerate guard for reflected constraints and indexes."""

    if type_ == "table":
        return name in ACTIVE_OWNED_TABLES
    table = getattr(object_, "table", None)
    return table is None or table.name in ACTIVE_OWNED_TABLES


def active_metadata(metadata: MetaData) -> MetaData:
    """Copy only active owned tables for Alembic comparison.

    ``Base.metadata`` intentionally remains complete so historical unit tests
    and old revisions can build their fixtures.  Alembic's active target must
    not contain the retired projection models, otherwise an autogenerate pass
    could propose recreating them after the guarded drop.

    ``tabUser`` used to be copied in here so the retained owner foreign keys
    could resolve.  There are no such foreign keys any more, so the ERP table
    is simply absent -- which is what ``include_name``/``include_object``
    always claimed and now no longer have to compensate for.
    """

    target = MetaData()
    for table in metadata.tables.values():
        if table.name in ACTIVE_OWNED_TABLES:
            table.to_metadata(target)
    return target


# ---------------------------------------------------------------------------
# Replaying the already-applied revisions against a standalone database
# ---------------------------------------------------------------------------

def suppress_external_erp_foreign_keys() -> Callable[[], None]:
    """Let applied revisions replay where no ``tab*`` table exists.

    Revisions up to ``20261012`` hard-code ``["tabUser.name"]`` as a foreign-key
    target, and an applied revision must never be edited.  Replaying them
    against our own empty database would therefore fail at the first
    ``CREATE TABLE`` -- not because the schema needs the ERP, but because a
    historical statement names it.

    This installs the one narrow rule that makes those statements replayable:
    a foreign key whose *referred* table is ERP-owned
    (``scr.DB.external_user.is_external_erp_table``) is not emitted.  It is
    scoped to exactly that case -- every foreign key between our own tables is
    emitted unchanged, and a non-ERP target is untouched -- and it is installed
    by ``alembic/env.py`` for the duration of a migration run only.

    Both of Alembic's paths need covering:

    * inline, inside ``CREATE TABLE`` -- SQLAlchemy's
      ``create_table_constraints`` already drops a constraint whose compiled
      text is ``None``, so returning ``None`` from the visitor is the supported
      way to omit one;
    * standalone, from ``op.create_foreign_key`` -- which goes through
      ``DefaultImpl.add_constraint`` and must simply not execute.

    Returns a callable that restores both, so a test can prove the patch is
    scoped rather than global.
    """

    from alembic.ddl.impl import DefaultImpl
    from sqlalchemy.sql.compiler import DDLCompiler

    original_visit = DDLCompiler.visit_foreign_key_constraint
    original_add = DefaultImpl.add_constraint

    def visit_foreign_key_constraint(self, constraint, **kw):  # type: ignore[no-untyped-def]
        if is_external_erp_table(_referred_table_name(constraint)):
            return None
        return original_visit(self, constraint, **kw)

    def add_constraint(self, const):  # type: ignore[no-untyped-def]
        if is_external_erp_table(_referred_table_name(const)):
            return None
        return original_add(self, const)

    DDLCompiler.visit_foreign_key_constraint = visit_foreign_key_constraint
    DefaultImpl.add_constraint = add_constraint

    def restore() -> None:
        DDLCompiler.visit_foreign_key_constraint = original_visit
        DefaultImpl.add_constraint = original_add

    return restore


def _referred_table_name(constraint: Any) -> str | None:
    """Return a constraint's referred table name without resolving metadata.

    ``ForeignKeyConstraint.referred_table`` raises for an unresolved target, and
    a historical revision's ``["tabUser.name"]`` is exactly that: a target with
    no ``Table`` object anywhere.  The element's ``_table_key`` is the parsed
    name, which is what this rule needs.
    """

    elements = getattr(constraint, "elements", None)
    if not elements:
        return None
    # ``_colspec`` is the target exactly as the author wrote it: the string a
    # historical revision passed, or a resolved ``Column`` for a target this
    # package's own metadata defines.
    spec = getattr(elements[0], "_colspec", None)
    if isinstance(spec, str):
        parts = spec.split(".")
        # "table.column" or "schema.table.column"; a bare column name has no
        # table to judge and is never an ERP reference.
        return parts[-2] if len(parts) >= 2 else None
    return getattr(getattr(spec, "table", None), "name", None)


# ---------------------------------------------------------------------------
# Instant-DDL row-size recovery, shared by the revisions that drop a column
# ---------------------------------------------------------------------------
#
# MariaDB/MySQL ``ER_TOO_BIG_ROWSIZE``.  MariaDB performs ``DROP COLUMN`` with
# ``ALGORITHM=INSTANT`` by default, which does not reclaim the dropped column's
# space: InnoDB keeps one metadata slot per instantly-dropped column, and every
# such slot counts against the clustered index's ``8126``-byte row-size budget
# until the table is physically rebuilt.  Enough upgrade/downgrade pairs on one
# table therefore make the *next* ``DROP COLUMN`` fail with ``1118``.
#
# Measured on the pinned server (MariaDB 11.8.9), starting from a freshly
# rebuilt table: 353 instant ``ADD``/``DROP`` cycles on
# ``rag_library_versions`` and 349 on ``retrieval_results`` before the drop
# refuses.  The count is identical for a ``TEXT`` scratch column and for a
# ``VARCHAR(1000)`` one, which is what identifies the cost as a fixed
# per-dropped-column metadata slot rather than the dropped column's declared
# width -- so narrowing a column buys nothing against it.
ER_TOO_BIG_ROWSIZE = 1118


def is_row_size_error(error: BaseException) -> bool:
    """Report whether ``error`` is specifically ``ER_TOO_BIG_ROWSIZE``.

    Narrow on purpose.  Any other failure must propagate unchanged: a rebuild
    is a real cost and is justified only by the one condition it repairs.
    """

    original = getattr(error, "orig", None)
    arguments = getattr(original, "args", ()) or ()
    if arguments and arguments[0] == ER_TOO_BIG_ROWSIZE:
        return True
    # Some drivers surface the code only in the message text.
    return "1118" in str(original) and "row size too large" in str(original).lower()


def drop_column_reclaiming_row_size(bind, table: str, column: str) -> None:
    """Drop ``column`` at the normal instant cost; rebuild only if forced to.

    Why the rebuild is conditional, and not simply always issued
    -----------------------------------------------------------
    A rebuild is ``O(table size)`` and holds the table, so issuing one
    unconditionally would charge every rollback for a condition that needs
    ~341 previous rollbacks to arise -- on the project's largest ledger that
    is strictly worse than the defect.  It is equally wrong to guess a
    threshold: ``information_schema.INNODB_SYS_TABLES.N_COLS``,
    ``INNODB_SYS_COLUMNS`` and ``INNODB_SYS_FIELDS`` were each measured and
    none of them moves when a column is instantly dropped, so no cheap
    precondition exists to test.

    What does exist is the failure itself, which is precise, local and
    non-destructive: the ``DROP`` either works or raises ``1118`` having
    changed nothing.  So the drop is attempted at its normal instant cost and
    the rebuild is paid **only** on the cycle that actually fails, converting
    a hard migration abort into a completed downgrade.

    Why this lives here rather than in each revision
    ------------------------------------------------
    Four applied revisions carried a byte-identical copy of it.  The objection
    on record against sharing was that "a revision importing a sibling
    revision would make applied history depend on an import path Alembic does
    not guarantee" -- and that objection is correct: ``alembic`` loads every
    revision with ``importlib.util.spec_from_file_location``
    (``alembic.util.pyfiles.load_module_py``), exactly as the test mirrors
    under ``test/alembic/versions/`` do, so a revision module's
    ``__package__`` is ``''`` and no sibling-revision import can resolve.
    It does not apply to *this* module: an absolute ``scr.DB`` import resolves
    under both loaders through ``sys.path``, which ``alembic.ini``'s
    ``prepend_sys_path = .`` guarantees for a migration run, and all 21
    applied revisions already depend on exactly that path for
    ``owned_table_name``.  Verified under both loaders rather than assumed.

    ``table`` is re-checked against ``owned_table_name`` here, so the
    ``ALTER TABLE ... FORCE`` this may issue can only ever name a RAG-owned
    table and never a ``tab*`` one.  Every caller already passes a name that
    came from ``owned_table_name``, so the check refuses nothing a revision
    does today; it makes the claim structural instead of conventional.

    ``alembic`` is imported inside the function, like
    ``suppress_external_erp_foreign_keys`` above: this module is also imported
    by application code (``scr/stores/access/identity_retirement.py``), and
    ``alembic`` is declared in ``requirements-chat.txt`` and
    ``requirements-test.txt`` but **not** in ``requirements-api.txt``.  A
    module-level import would make the API image's ``scr.main`` smoke-import
    depend on a package it does not ship.
    """

    from alembic import op

    owned_table_name(table)
    try:
        op.drop_column(table, column)
    except OperationalError as error:
        if not is_row_size_error(error):
            raise
        # The instant drop refused because this table's accumulated
        # dropped-column metadata has exhausted the row-size budget, and it
        # refused having changed nothing.  Reclaim the slots with a null
        # rebuild -- no column, index, constraint or row changes, so it cannot
        # mask a schema defect -- then drop at the normal cost.
        bind.execute(text(f"ALTER TABLE {table} FORCE"))
        op.drop_column(table, column)

# Retained so callers that still want the Frappe-shaped reference table can
# reach it from here without importing the ERP module directly.  It is not an
# FK target and is not part of ``active_metadata``.
__all__ = [
    "ACTIVE_OWNED_TABLES", "CLEAR_REFERENCE", "ER_TOO_BIG_ROWSIZE",
    "HISTORICAL_OWNED_TABLES", "IDENTITY_COLUMNS", "ACTIVE_IDENTITY_COLUMNS", "BROWSER_AUTH_OWNED_TABLES", "LIBRARY_OWNED_TABLES",
    "RAVEN_INBOX_OWNED_TABLES", "MOBILE_ASSISTANT_OWNED_TABLES", "MOBILE_ASSISTANT_IDENTITY_COLUMNS",
    "OWNED_TABLES", "PURGE_ROW", "RETAIN_ROW", "RETIRED_TRACE_TABLES", "active_metadata",
    "drop_column_reclaiming_row_size", "external_user_table", "include_name",
    "include_object", "is_row_size_error", "owned_table_name",
    "purge_retired_identity", "suppress_external_erp_foreign_keys",
]
