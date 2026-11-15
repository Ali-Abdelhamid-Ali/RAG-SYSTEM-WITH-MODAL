"""Mirrors ``alembic/versions/20261014_local_identity_boundary.py``.

Three separate claims are proved here, and none of them can be proved on
SQLite:

1. **No owned table references the ERP any more**, read back from
   ``information_schema`` on a database that really ran the whole chain.
2. **The full schema builds with no ERP object present at all.**  The shared
   ``migrated_native_schema`` fixture deliberately seeds a Frappe-shaped
   ``tabUser``, which is the right default for the rest of the suite and
   exactly the wrong thing for this claim -- a schema that happens to have
   ``tabUser`` proves nothing about one that does not.  So this module
   provisions its own sibling schema inside the same guarded disposable
   namespace, with nothing in it, migrates from ``base``, and drops it again.
3. **The replacement for the dropped ``ON DELETE CASCADE`` actually works.**
   This is the claim that matters most, because the cascade used to happen
   invisibly and its absence would also be invisible.  All three retention
   rules are exercised on real rows: a purge deletes, a clear nulls, and a
   retain leaves the row exactly where it was and says so in the report.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, make_url, text

from scr.DB.migration import (
    CLEAR_REFERENCE, IDENTITY_COLUMNS, PURGE_ROW, RETAIN_ROW, RETIRED_TRACE_TABLES, purge_retired_identity,
)


ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261014_local_identity_boundary.py"
SOURCE = REVISION.read_text(encoding="utf-8")

ERP_FOREIGN_KEY_COUNT = 14
REPLACEMENT_INDEXES = {
    "user_memory_facts": "ix_user_memory_facts_approved_by",
    "training_examples": "ix_training_examples_reviewer",
    "rag_library_audit": "ix_rag_library_audit_actor",
}
LIBRARY_REPLACEMENT_INDEXES = {
    "ix_rag_library_versions_created_by",
    "ix_rag_library_versions_approved_by",
}


# Current head retains six library relationships, two opaque auth family
# relationships and one immutable feedback delivery relationship. No ERP target.
EXPECTED_OWNED_FOREIGN_KEYS = {
    ("rag_library_nodes", "parent_id", "rag_library_nodes", "id", "RESTRICT"),
    ("rag_library_versions", "resource_id", "rag_library_resources", "id", "CASCADE"),
    ("rag_library_jobs", "resource_id", "rag_library_resources", "id", "CASCADE"),
    ("rag_library_jobs", "version_id", "rag_library_versions", "id", "CASCADE"),
    ("rag_library_resource_key_aliases", "resource_id", "rag_library_resources", "id", "CASCADE"),
    ("rag_library_search_leases", "resource_id", "rag_library_resources", "id", "CASCADE"),
    ("rag_library_search_leases", "version_id", "rag_library_versions", "id", "CASCADE"),
    ("rag_browser_auth_refresh", "family_id", "rag_browser_auth_families", "id", "CASCADE"),
    ("rag_browser_auth_access", "family_id", "rag_browser_auth_families", "id", "CASCADE"),
    ("rag_student_feedback_events", "job_id", "rag_chat_jobs", "id", "CASCADE"),
}

def _owned_foreign_keys(connection):
    # MariaDB's inspector can omit the default RESTRICT action. Read the
    # authoritative rule, without treating missing reflection as authorization.
    rows = connection.execute(text(
        "SELECT kcu.TABLE_NAME, kcu.COLUMN_NAME, kcu.REFERENCED_TABLE_NAME, "
        "kcu.REFERENCED_COLUMN_NAME, rc.DELETE_RULE, kcu.REFERENCED_TABLE_SCHEMA "
        "FROM information_schema.KEY_COLUMN_USAGE kcu "
        "JOIN information_schema.REFERENTIAL_CONSTRAINTS rc "
        "ON rc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA "
        "AND rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
        "AND rc.TABLE_NAME = kcu.TABLE_NAME "
        "WHERE kcu.CONSTRAINT_SCHEMA = DATABASE() "
        "AND kcu.REFERENCED_TABLE_NAME IS NOT NULL"
    )).all()
    schema = connection.execute(text("SELECT DATABASE()")).scalar_one()
    assert all(row[5] == schema for row in rows), "foreign schema reference survived"
    return [tuple(row[:5]) for row in rows]


def _assignment(name: str):
    tree = ast.parse(SOURCE, filename=str(REVISION))
    for item in tree.body:
        if isinstance(item, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in item.targets
        ):
            return ast.literal_eval(item.value)
        # The tuple constants in this revision are annotated assignments.
        if (
            isinstance(item, ast.AnnAssign)
            and isinstance(item.target, ast.Name)
            and item.target.id == name
            and item.value is not None
        ):
            return ast.literal_eval(item.value)
    raise AssertionError(f"{name} missing from {REVISION.name}")


def test_revision_extends_the_single_linear_head_without_editing_its_predecessors() -> None:
    assert _assignment("revision") == "20261014_local_identity_boundary"
    assert _assignment("down_revision") == "20261013_library_utc_default"
    assert len(_assignment("revision")) <= 32
    # The applied revisions keep their hard-coded ERP targets, byte for byte.
    for name, needle in (
        ("20260926_chat_history.py", '["tabUser.name"]'),
        ("20260926_chat_memory.py", '["tabUser.name"]'),
        ("20260930_raven_native_refs.py", '"tabUser"'),
        ("20261005_rag_library_core.py", '["tabUser.name"]'),
    ):
        assert needle in (ROOT / "alembic" / "versions" / name).read_text(encoding="utf-8")


def test_the_downgrade_never_recreates_a_foreign_key_into_the_university_schema() -> None:
    """A downgrade must not be able to re-couple us to their database.

    Recreating the keys would need an ERP object a standalone database does not
    have, and three of them were ``RESTRICT`` -- our rows refusing their
    ``DELETE`` of their own user.  Re-coupling is a deployment decision with
    its own review, not something a ``downgrade`` does by itself.
    """

    tree = ast.parse(SOURCE, filename=str(REVISION))
    downgrade = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
    )
    created = [
        node for node in ast.walk(downgrade)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"create_foreign_key", "create_table"}
    ]
    assert created == []
    assert "tabUser" not in ast.get_source_segment(SOURCE, downgrade)


def test_the_revision_reaches_every_table_through_the_ownership_guard() -> None:
    """No ``op`` call may name a table directly.

    ``owned_table_name`` is the only thing standing between a handwritten
    revision and a table this package does not own -- autogenerate's filters
    cannot constrain raw SQL.  The guard is useless if a single call bypasses
    it, so the check here is structural: **every** table argument passed to an
    ``op.*`` operation must be a name bound from the guard, never a string
    literal.
    """

    tree = ast.parse(SOURCE, filename=str(REVISION))
    operations = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "op"
    ]
    assert operations, "the revision performs no schema operation at all"
    # Argument position of the table name, per operation.
    table_argument = {
        "drop_constraint": 1, "create_index": 1, "drop_index": None, "alter_column": 0,
    }
    literals: list[str] = []
    for call in operations:
        name = call.func.attr
        if name not in table_argument:
            # ``op.execute`` takes SQL, which is checked separately below.
            continue
        position = table_argument[name]
        if position is None:
            argument = next(
                (keyword.value for keyword in call.keywords if keyword.arg == "table_name"), None
            )
        else:
            argument = call.args[position] if len(call.args) > position else None
        assert argument is not None, f"op.{name} has no table argument to check"
        if isinstance(argument, ast.Constant):
            literals.append(f"op.{name}({argument.value!r})")
    assert literals == [], f"these operations bypass the ownership guard: {literals}"

    # The raw statement the revision does execute must also be gated.
    executes = [call for call in operations if call.func.attr == "execute"]
    assert executes, "the lease repair must run its DELETE through op.execute"
    for call in executes:
        rendered = ast.get_source_segment(SOURCE, call) or ""
        assert "owned_table_name(" in rendered, rendered

    assert len(_assignment("_OFFLINE_KNOWN_ERP_FOREIGN_KEYS")) == ERP_FOREIGN_KEY_COUNT
    # Every table the offline list names is one the identity registry knows,
    # so the two cannot drift apart.
    offline_tables = {table for table, _name in _assignment("_OFFLINE_KNOWN_ERP_FOREIGN_KEYS")}
    # ... plus the four trace tables ``20261016_drop_trace_tables`` dropped
    # later (M8.2): their rules left the registry, the applied revision stays.
    assert offline_tables == {table for table, _c, _r in IDENTITY_COLUMNS} | RETIRED_TRACE_TABLES
    assert _assignment("_LEASES") == "rag_library_search_leases"
    assert {table for table, _column, _index in _assignment("_REPLACEMENT_INDEXES")} <= offline_tables


@pytest.mark.non_rag_mariadb
def test_no_owned_table_keeps_a_foreign_key_into_the_erp_after_the_cutover(
    migrated_native_schema,
) -> None:
    """Read from ``information_schema``, not from the ORM's intentions.

    The ORM is asserted separately in ``test/scr/DB/test_migration.py``.  This
    one is about the *database*: a key created by an applied revision and never
    dropped would be invisible to a metadata-only check.
    """

    with migrated_native_schema.connect() as connection:
        keys = connection.execute(
            text(
                "SELECT kcu.TABLE_NAME, kcu.COLUMN_NAME, kcu.CONSTRAINT_NAME, "
                "       kcu.REFERENCED_TABLE_NAME, rc.DELETE_RULE "
                "FROM information_schema.KEY_COLUMN_USAGE kcu "
                "JOIN information_schema.REFERENTIAL_CONSTRAINTS rc "
                "  ON rc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA "
                " AND rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
                "WHERE kcu.CONSTRAINT_SCHEMA = DATABASE() "
                "  AND kcu.REFERENCED_TABLE_NAME IS NOT NULL"
            )
        ).all()
        # ``training_examples`` and ``rag_library_audit`` (two of the three
        # replacement-index tables) were dropped by ``20261016`` (M8.2).
        owned_keys = _owned_foreign_keys(connection)
        present = set(inspect(connection).get_table_names())
        indexes = {
            table: {index["name"] for index in inspect(connection).get_indexes(table)}
            for table in (*REPLACEMENT_INDEXES, "rag_library_versions")
            if table in present
        }

    external = [row for row in keys if str(row[3]).startswith("tab")]
    assert external == [], f"foreign keys into the ERP survived the cutover: {external}"
    assert len(keys) == len(owned_keys) == 10  # + rag_library_resource_key_aliases.resource_id (2026-11-08)
    assert set(owned_keys) == EXPECTED_OWNED_FOREIGN_KEYS

    for table, index_name in REPLACEMENT_INDEXES.items():
        if table not in indexes:
            continue
        assert index_name in indexes[table], f"{table} lost its replacement index"
    assert LIBRARY_REPLACEMENT_INDEXES <= indexes["rag_library_versions"]
    # InnoDB's auto-created foreign-key index was named after the column.
    # Leaving one behind under that name would drift from the ORM for ever and
    # would make autogenerate propose dropping it on every future pass.
    stale = {"approved_by_user_id", "reviewer_user_id", "actor_user_id", "created_by_user_id"}
    for table, names in indexes.items():
        assert not (stale & names), f"{table} kept an InnoDB-named foreign-key index: {stale & names}"


@pytest.mark.non_rag_mariadb
def test_the_whole_schema_migrates_from_base_into_a_database_with_no_erp_object(
    synthetic_mariadb_engine, synthetic_mariadb_target, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance criterion for the separation, against a real server.

    ``tabUser`` is not created, not stubbed and not referenced.  If any applied
    revision still needed an ERP object, this would fail at the first
    ``CREATE TABLE`` rather than somewhere subtle later.
    """

    from alembic import command
    from alembic.config import Config

    from scr.DB.config import DatabaseSettings
    from test.conftest import SYNTHETIC_SCHEMA_PREFIX

    url = make_url(synthetic_mariadb_target.url)
    schema = f"{SYNTHETIC_SCHEMA_PREFIX}standalone_{uuid4().hex[:12]}"
    # Belt and braces: the drop below is destructive, so the name it is handed
    # must be one this test just built inside the guarded namespace.
    assert schema.startswith(SYNTHETIC_SCHEMA_PREFIX) and len(schema) > len(SYNTHETIC_SCHEMA_PREFIX)

    with synthetic_mariadb_engine.begin() as connection:
        connection.execute(
            text(f"CREATE DATABASE `{schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        )
    try:
        standalone = url.set(database=schema).render_as_string(hide_password=False)
        settings = DatabaseSettings(standalone)
        monkeypatch.setattr(
            DatabaseSettings, "from_environment", classmethod(lambda cls, *a, **k: settings)
        )
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
        monkeypatch.setenv("RAVEN_LEGACY_PROJECTION_RETIRE", "1")
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")

        engine = create_engine(standalone, hide_parameters=True)
        try:
            with engine.connect() as connection:
                tables = set(inspect(connection).get_table_names())
                revision = connection.execute(
                    text("SELECT version_num FROM rag_alembic_version")
                ).scalar_one()
                keys = connection.execute(
                    text(
                        "SELECT REFERENCED_TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE "
                        "WHERE CONSTRAINT_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL"
                    )
                ).scalars().all()
                owned_keys = _owned_foreign_keys(connection)
                triggers = connection.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.TRIGGERS "
                        "WHERE TRIGGER_SCHEMA = DATABASE()"
                    )
                ).scalar_one()
        finally:
            engine.dispose()
    finally:
        with synthetic_mariadb_engine.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{schema}`"))

    # ``head`` is now the next revision; this one is its down_revision.
    assert revision == "20261115_retire_completion"
    assert not any(name.startswith("tab") for name in tables), sorted(tables)
    assert {name for name in tables if name.startswith("tab")} == set()
    assert not any(str(name).startswith("tab") for name in keys)
    assert len(keys) == len(owned_keys) == 10  # + rag_library_resource_key_aliases.resource_id (2026-11-08)
    assert set(owned_keys) == EXPECTED_OWNED_FOREIGN_KEYS
    # The retired projections must stay retired on a fresh database too, and
    # so must the trace tables ``20261016_drop_trace_tables`` dropped (M8.2).
    assert {"chats", "messages"}.isdisjoint(tables)
    assert {
        "rag_chat_jobs", "user_memory_facts", "message_feedback",
        "retrieval_results", "rag_library_nodes", "rag_library_resources",
        "rag_library_versions", "rag_library_jobs",
        "rag_library_search_leases", "rag_library_resource_key_aliases", "rag_alembic_version",
    "rag_browser_auth_transactions", "rag_browser_auth_identities",
    "rag_browser_auth_families", "rag_browser_auth_refresh", "rag_browser_auth_access",
    "rag_browser_auth_gate", "rag_student_feedback_events", "rag_student_feedback_gate",
    "rag_raven_inbox_cursors", "rag_mobile_assistant_turns",
    "rag_checkpoint_ownership", "rag_identity_retirement_operations", "rag_identity_retirement_subjects",
    "rag_retirement_semantic_receipts", "rag_private_upload_reservations", "rag_mobile_image_reservations",
    "rag_retirement_checkpoint_receipts", "rag_retirement_cache_drains", "rag_retirement_sql_receipts",
    "rag_retirement_raven_manifest", "rag_retirement_raven_receipts", "rag_retirement_trace_inventory",
    "rag_retirement_trace_provider_inventory", "rag_retirement_trace_receipts", "rag_retirement_trace_scope_receipts",
    "rag_retirement_completions",
    } == tables
    # The provenance and owner triggers are the application-level enforcement
    # that survives; losing them here would mean the standalone path is weaker
    # than the co-tenanted one.  Six remain: the owner pair on
    # ``user_memory_facts`` and the provenance pairs on ``message_feedback``
    # and ``retrieval_results``.
    assert triggers == 6


@pytest.mark.non_rag_mariadb
def test_the_retention_sweep_reproduces_cascade_set_null_and_restrict_on_real_rows(
    migrated_native_schema,
) -> None:
    """What replaces the dropped ``ON DELETE CASCADE``, proved end to end.

    The old behaviour was a side effect of the university deleting one of their
    own users: our rows vanished, with no record and no code to point at.  The
    replacement is ``purge_retired_identity``, and the three rules it has to
    reproduce are all exercised here on rows that really exist.

    The two identities matter.  ``retired`` is the one being swept.
    ``keeper`` is a second identity whose rows must be untouched -- a sweep that
    deletes correctly but too widely would pass a test that only looked at the
    retired identity's rows.
    """

    from sqlalchemy.orm import Session

    from scr.DB.models import RagChatJob, RagLibraryResource, RagLibraryVersion

    retired = f"retired.student.{uuid4().hex[:8]}@example.invalid"
    keeper = f"kept.student.{uuid4().hex[:8]}@example.invalid"
    moderator = f"moderator.{uuid4().hex[:8]}@example.invalid"

    with Session(migrated_native_schema) as session, session.begin():
        # PURGE_ROW + RETAIN_ROW on the same table: the retired identity owns
        # this resource and also created it.
        owned = RagLibraryResource(
            id=uuid4(), scope="private", course_ref="course/a", title="Owned by the retired student",
            owner_user_id=retired, created_by_user_id=retired,
        )
        # RETAIN_ROW alone: created by the retired identity, owned by someone
        # else.  Library provenance was ``RESTRICT``; it must survive.
        authored = RagLibraryResource(
            id=uuid4(), scope="private", course_ref="course/a", title="Created by, owned by another",
            owner_user_id=keeper, created_by_user_id=retired,
        )
        untouched = RagLibraryResource(
            id=uuid4(), scope="private", course_ref="course/a", title="Nothing to do with the sweep",
            owner_user_id=keeper, created_by_user_id=keeper,
        )
        session.add_all([owned, authored, untouched])
        session.flush()
        # CLEAR_REFERENCE: approval was ``SET NULL``; the version stays, the
        # approver is forgotten.
        approved = RagLibraryVersion(
            id=uuid4(), resource_id=authored.id, version_number=1, original_retention="private",
            created_by_user_id=moderator, approved_by_user_id=retired,
        )
        # A version of the *owned* resource: it must disappear with its parent
        # through the foreign key between our own tables, which still exists.
        child = RagLibraryVersion(
            id=uuid4(), resource_id=owned.id, version_number=1, original_retention="private",
            created_by_user_id=retired, approved_by_user_id=None,
        )
        job = RagChatJob(
            id=uuid4(), job_key=f"probe-{uuid4().hex}", kind="answer", owner_user_id=retired,
            site="probe.invalid", channel_id=f"channel-{uuid4().hex[:8]}",
            question_message_id=f"message-{uuid4().hex[:8]}",
        )
        kept_job = RagChatJob(
            id=uuid4(), job_key=f"probe-{uuid4().hex}", kind="answer", owner_user_id=keeper,
            site="probe.invalid", channel_id=f"channel-{uuid4().hex[:8]}",
            question_message_id=f"message-{uuid4().hex[:8]}",
        )
        # ``rag_library_audit`` (also RESTRICT) was dropped in M8.2; library
        # audit is a log line now, outside the purge.
        session.add_all([approved, child, job, kept_job])
        owned_id, authored_id, untouched_id = owned.id, authored.id, untouched.id
        approved_id, child_id, job_id, kept_job_id = (
            approved.id, child.id, job.id, kept_job.id,
        )

    with migrated_native_schema.begin() as connection:
        report = purge_retired_identity(connection, retired)

    with Session(migrated_native_schema) as session:
        # --- former CASCADE: the rows are gone -------------------------------
        assert session.get(RagLibraryResource, owned_id) is None
        assert session.get(RagChatJob, job_id) is None
        # ... and the still-enforced key between our own tables took the child
        # version with it, exactly as it did before the cutover.
        assert session.get(RagLibraryVersion, child_id) is None

        # --- former SET NULL: the row stays, the reference is cleared --------
        version = session.get(RagLibraryVersion, approved_id)
        assert version is not None
        assert version.approved_by_user_id is None
        assert version.created_by_user_id == moderator

        # --- former RESTRICT: deliberately retained -------------------------
        retained_resource = session.get(RagLibraryResource, authored_id)
        assert retained_resource is not None
        assert retained_resource.created_by_user_id == retired

        # --- the other identity is untouched --------------------------------
        assert session.get(RagLibraryResource, untouched_id) is not None
        assert session.get(RagChatJob, kept_job_id) is not None

    # The report is the audit record the silent cascade never produced: a
    # caller that logs it can say exactly what the retirement did.
    assert report["rag_library_resources.owner_user_id"] == 1
    assert report["rag_chat_jobs.owner_user_id"] == 1
    assert report["rag_library_versions.approved_by_user_id"] == 1
    # ``owned`` was deleted, so only ``authored`` is still counted as retained.
    assert report["retained.rag_library_resources.created_by_user_id"] == 1
    assert all(count > 0 for count in report.values())
    assert all(
        key.split(".")[0] in {"retained", *{t for t, _c, _r in IDENTITY_COLUMNS}}
        for key in report
    )

    # A second sweep of the same identity is a no-op for the purge rules and
    # keeps reporting the retained rows -- it must stay safe to re-run.
    with migrated_native_schema.begin() as connection:
        again = purge_retired_identity(connection, retired)
    assert "rag_library_resources.owner_user_id" not in again
    assert "rag_chat_jobs.owner_user_id" not in again
    assert again["retained.rag_library_resources.created_by_user_id"] == 1

    assert {rule for _t, _c, rule in IDENTITY_COLUMNS} == {PURGE_ROW, CLEAR_REFERENCE, RETAIN_ROW}


@pytest.mark.non_rag_mariadb
def test_a_search_lease_can_no_longer_be_created_without_an_expiry(
    migrated_native_schema,
) -> None:
    """The nullability drift this revision also repairs.

    ``20261005`` created ``rag_library_search_leases.expires_at`` ``NOT NULL``
    and a draft of ``20261013`` relaxed it while repairing timestamp defaults.
    A lease with no expiry is never live under ``expires_at > now`` and never
    reclaimable either -- it is invisible to both halves of the fence -- so the
    column must refuse ``NULL`` outright.
    """

    from sqlalchemy.exc import IntegrityError, OperationalError
    from sqlalchemy.orm import Session

    from scr.DB.models import RagLibraryResource, RagLibraryVersion

    actor = f"lease.actor.{uuid4().hex[:8]}@example.invalid"
    with Session(migrated_native_schema) as session, session.begin():
        resource = RagLibraryResource(
            id=uuid4(), scope="private", course_ref="course/a", title="Lease probe",
            owner_user_id=actor, created_by_user_id=actor,
        )
        session.add(resource)
        session.flush()
        version = RagLibraryVersion(
            id=uuid4(), resource_id=resource.id, version_number=1,
            original_retention="private", created_by_user_id=actor,
        )
        session.add(version)
        version_id, resource_id = version.id, resource.id

    with migrated_native_schema.connect() as connection:
        nullable = connection.execute(
            text(
                "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rag_library_search_leases' "
                "AND COLUMN_NAME = 'expires_at'"
            )
        ).scalar_one()
    assert nullable == "NO"

    with pytest.raises((IntegrityError, OperationalError)):
        with migrated_native_schema.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO rag_library_search_leases "
                    "(id, resource_id, version_id, holder, expires_at) "
                    "VALUES (:id, :resource_id, :version_id, :holder, NULL)"
                ),
                {
                    "id": uuid4().hex, "resource_id": resource_id.hex,
                    "version_id": version_id.hex, "holder": "probe",
                },
            )

    # A lease *with* an expiry is still accepted, so the repair did not make
    # the table unusable.
    with migrated_native_schema.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO rag_library_search_leases "
                "(id, resource_id, version_id, holder, expires_at) "
                "VALUES (:id, :resource_id, :version_id, :holder, UTC_TIMESTAMP(6))"
            ),
            {
                "id": uuid4().hex, "resource_id": resource_id.hex,
                "version_id": version_id.hex, "holder": "probe",
            },
        )
        stored = connection.execute(
            text("SELECT expires_at FROM rag_library_search_leases WHERE holder = 'probe'")
        ).scalar_one()
        server_utc = connection.execute(text("SELECT UTC_TIMESTAMP(6)")).scalar_one()
    assert isinstance(stored, datetime)
    assert abs(stored - server_utc) < timedelta(minutes=5)
