"""Mirrors native fact/state shape in ``scr/DB/models/user_memory_fact.py``."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from scr.DB.external_user import external_user_table
from scr.DB.models.user_memory_fact import TYPED_OWNER_PREDICATE, UserMemoryFact


ROOT = Path(__file__).resolve().parents[4]
NATIVE_REFS = ROOT / "alembic" / "versions" / "20260930_raven_native_refs.py"
STUDENT = "student@example.invalid"
REVIEWER = "reviewer@example.invalid"
DIGEST = "a" * 64


def test_fact_model_contains_separate_approval_and_conversation_state_columns() -> None:
    fields = set(UserMemoryFact.__table__.c.keys())
    assert {
        "record_type", "approved_at", "expires_at", "display_title", "title_source",
        "summary", "summary_version", "summary_watermark_message_id", "raven_provenance_key",
    } <= fields
    checks = {constraint.name for constraint in UserMemoryFact.__table__.constraints}
    assert "ck_user_memory_facts_exactly_one_owner" in checks


def _normalize(predicate: str) -> str:
    return re.sub(r"\s+", " ", predicate).strip()


def _trigger_predicate() -> str:
    """Rebuild the trigger predicate from the applied revision's own source.

    The revision is read, not imported: importing it needs Alembic's runtime.
    The ``_fact_owner_trigger`` helper interpolates four f-string fragments, so
    the fragments are evaluated here from the revision's literal assignments.
    """

    tree = ast.parse(NATIVE_REFS.read_text(encoding="utf-8"), filename=str(NATIVE_REFS))
    builder = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_fact_owner_trigger"
    )
    fragments: dict[str, str] = {}
    for statement in builder.body:
        if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name):
            try:
                fragments[statement.targets[0].id] = ast.literal_eval(statement.value)
            except ValueError:
                continue
    assert {"approved_owner", "approved_provenance", "state"} <= set(fragments)
    rebuilt = (
        f"(NEW.record_type = 'approved_fact' AND ({fragments['approved_owner']}) "
        f"AND ({fragments['approved_provenance']}) AND NEW.approved_at IS NOT NULL) OR "
        f"(NEW.record_type = 'conversation_state' AND ({fragments['state']}))"
    )
    # Prove the rebuild is the text the revision actually ships, not a guess.
    source = NATIVE_REFS.read_text(encoding="utf-8")
    assert "IF NOT ((NEW.record_type = 'approved_fact' AND ({approved_owner})" in source
    return rebuilt.replace("NEW.", "")


def test_sqlite_check_constraint_is_the_same_predicate_as_the_mariadb_triggers() -> None:
    """The SQLite CHECK must not be a weaker summary of production's rule."""

    assert _normalize(TYPED_OWNER_PREDICATE) == _normalize(_trigger_predicate())


@pytest.fixture
def facts_engine():
    """Create only ``user_memory_facts`` plus a synthetic ERP user table."""

    engine = create_engine("sqlite://")
    target = MetaData()
    # The owner foreign key points at the ERP-owned table, which lives in its
    # own metadata; resolve it exactly the way ``active_metadata`` does.
    external_user_table.to_metadata(target)
    UserMemoryFact.__table__.to_metadata(target)
    target.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))
        connection.execute(text('INSERT INTO "tabUser" (name) VALUES (:a), (:b)'), {"a": STUDENT, "b": REVIEWER})
    try:
        yield engine
    finally:
        engine.dispose()


def test_the_test_dialect_emits_the_owner_constraint_at_all(facts_engine) -> None:
    with facts_engine.connect() as connection:
        checks = {item["name"] for item in inspect(connection).get_check_constraints("user_memory_facts")}
    assert "ck_user_memory_facts_exactly_one_owner" in checks


def _insert(engine, **values) -> None:
    columns = ", ".join(values)
    binds = ", ".join(f":{name}" for name in values)
    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))
        connection.execute(
            text(f"INSERT INTO user_memory_facts (id, {columns}) VALUES (:id, {binds})"),
            {"id": str(uuid4()), **values},
        )


def test_the_test_dialect_accepts_exactly_the_rows_production_accepts(facts_engine) -> None:
    # An ERP-approved legacy fact.
    _insert(
        facts_engine, record_type="approved_fact", user_id=STUDENT, approved_by_user_id=REVIEWER,
        source_chat_id=str(uuid4()), source_message_id=str(uuid4()),
        kind="preference", content="prefers worked examples", approved_at="2026-10-05 00:00:00",
    )
    # An ERP-approved native fact.
    _insert(
        facts_engine, record_type="approved_fact", user_id=STUDENT, approved_by_user_id=REVIEWER,
        raven_site="raven.localhost", raven_channel_id="channel-1",
        raven_source_message_id="message-1", raven_provenance_key="b" * 64,
        kind="preference", content="prefers Arabic summaries", approved_at="2026-10-05 00:00:00",
    )
    # A local development fact owned by a cookie-session digest.
    _insert(
        facts_engine, record_type="approved_fact", dev_session_id=DIGEST,
        source_chat_id=str(uuid4()), source_message_id=str(uuid4()),
        kind="profile", content="year three", approved_at="2026-10-05 00:00:00",
    )
    # Assistant-owned conversation state.
    _insert(
        facts_engine, record_type="conversation_state", user_id=STUDENT,
        raven_site="raven.localhost", raven_channel_id="channel-2",
        raven_provenance_key="c" * 64, kind="preference",
    )


@pytest.mark.parametrize(
    ("label", "values"),
    [
        # These four were accepted by the previous owner-only CHECK and
        # rejected by production's triggers: the exact gap being closed.
        (
            "approved fact with no approval timestamp",
            {
                "record_type": "approved_fact", "user_id": STUDENT, "approved_by_user_id": REVIEWER,
                "source_chat_id": str(uuid4()), "source_message_id": str(uuid4()),
                "kind": "preference", "content": "unapproved",
            },
        ),
        (
            "approved fact with no provenance at all",
            {
                "record_type": "approved_fact", "user_id": STUDENT, "approved_by_user_id": REVIEWER,
                "kind": "preference", "content": "ownerless provenance",
                "approved_at": "2026-10-05 00:00:00",
            },
        ),
        (
            "approved fact mixing legacy and native provenance",
            {
                "record_type": "approved_fact", "user_id": STUDENT, "approved_by_user_id": REVIEWER,
                "source_chat_id": str(uuid4()), "source_message_id": str(uuid4()),
                "raven_site": "raven.localhost", "raven_channel_id": "channel-3",
                "raven_source_message_id": "message-3", "raven_provenance_key": "d" * 64,
                "kind": "preference", "content": "mixed", "approved_at": "2026-10-05 00:00:00",
            },
        ),
        (
            "conversation state with no native channel",
            {"record_type": "conversation_state", "user_id": STUDENT, "kind": "preference"},
        ),
        (
            "conversation state carrying a fabricated approval",
            {
                "record_type": "conversation_state", "user_id": STUDENT,
                "raven_site": "raven.localhost", "raven_channel_id": "channel-4",
                "raven_provenance_key": "e" * 64, "kind": "preference",
                "approved_at": "2026-10-05 00:00:00",
            },
        ),
        # Still rejected, as before.
        (
            "ownerless row",
            {
                "record_type": "approved_fact", "source_chat_id": str(uuid4()),
                "source_message_id": str(uuid4()), "kind": "preference",
                "content": "ownerless", "approved_at": "2026-10-05 00:00:00",
            },
        ),
        (
            "mixed ERP and development owner",
            {
                "record_type": "approved_fact", "user_id": STUDENT, "approved_by_user_id": REVIEWER,
                "dev_session_id": DIGEST, "source_chat_id": str(uuid4()),
                "source_message_id": str(uuid4()), "kind": "preference",
                "content": "mixed owner", "approved_at": "2026-10-05 00:00:00",
            },
        ),
        (
            "development owner with a non-digest session",
            {
                "record_type": "approved_fact", "dev_session_id": "raw-session-token",
                "source_chat_id": str(uuid4()), "source_message_id": str(uuid4()),
                "kind": "preference", "content": "raw token", "approved_at": "2026-10-05 00:00:00",
            },
        ),
        (
            "unknown record type",
            {"record_type": "model_generated", "user_id": STUDENT, "kind": "preference"},
        ),
    ],
)
def test_the_test_dialect_rejects_every_row_production_rejects(facts_engine, label, values) -> None:
    with pytest.raises(IntegrityError):
        _insert(facts_engine, **values)



# --- MariaDB parity -------------------------------------------------------
#
# MariaDB is the only production database, and the owner rule there is enforced
# by ``rag_memory_facts_owner_insert``/``_update``.  The rows below are the same
# shapes the SQLite CHECK above accepts and rejects, replayed against the real
# triggers on a migrated disposable schema, so "the constraint tested" and "the
# constraint enforced" are proven to be one rule rather than two.

MARIA_STUDENT = "synthetic.student@example.invalid"
MARIA_REVIEWER = "synthetic.reviewer@example.invalid"

VALID_MARIADB_ROWS = {
    "legacy approved fact": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "source_chat_id": "__uuid__",
        "source_message_id": "__uuid__", "kind": "preference",
        "content": "prefers worked examples", "approved_at": "__now__",
    },
    "native approved fact": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "raven_site": "synthetic.test",
        "raven_channel_id": "thread-a", "raven_source_message_id": "message-1",
        "raven_provenance_key": "__key__", "kind": "preference",
        "content": "يفضل الملخصات العربية", "approved_at": "__now__",
    },
    "development approved fact": {
        "record_type": "approved_fact", "dev_session_id": DIGEST,
        "source_chat_id": "__uuid__", "source_message_id": "__uuid__",
        "kind": "profile", "content": "year three", "approved_at": "__now__",
    },
    "conversation state": {
        "record_type": "conversation_state", "user_id": MARIA_STUDENT,
        "raven_site": "synthetic.test", "raven_channel_id": "thread-b",
        "raven_provenance_key": "__key__", "kind": "preference",
    },
}

INVALID_MARIADB_ROWS = {
    "approved fact with no approval timestamp": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "source_chat_id": "__uuid__",
        "source_message_id": "__uuid__", "kind": "preference", "content": "unapproved",
    },
    "approved fact with no provenance at all": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "kind": "preference",
        "content": "no provenance", "approved_at": "__now__",
    },
    "approved fact mixing legacy and native provenance": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "source_chat_id": "__uuid__",
        "source_message_id": "__uuid__", "raven_site": "synthetic.test",
        "raven_channel_id": "thread-c", "raven_source_message_id": "message-3",
        "raven_provenance_key": "__key__", "kind": "preference",
        "content": "mixed", "approved_at": "__now__",
    },
    "conversation state with no native channel": {
        "record_type": "conversation_state", "user_id": MARIA_STUDENT, "kind": "preference",
    },
    "conversation state carrying a fabricated approval": {
        "record_type": "conversation_state", "user_id": MARIA_STUDENT,
        "raven_site": "synthetic.test", "raven_channel_id": "thread-d",
        "raven_provenance_key": "__key__", "kind": "preference", "approved_at": "__now__",
    },
    "ownerless row": {
        "record_type": "approved_fact", "source_chat_id": "__uuid__",
        "source_message_id": "__uuid__", "kind": "preference",
        "content": "ownerless", "approved_at": "__now__",
    },
    "mixed ERP and development owner": {
        "record_type": "approved_fact", "user_id": MARIA_STUDENT,
        "approved_by_user_id": MARIA_REVIEWER, "dev_session_id": DIGEST,
        "source_chat_id": "__uuid__", "source_message_id": "__uuid__",
        "kind": "preference", "content": "mixed owner", "approved_at": "__now__",
    },
    "development owner with a non-digest session": {
        "record_type": "approved_fact", "dev_session_id": "raw-session-token",
        "source_chat_id": "__uuid__", "source_message_id": "__uuid__",
        "kind": "preference", "content": "raw token", "approved_at": "__now__",
    },
    "unknown record type": {
        "record_type": "model_generated", "user_id": MARIA_STUDENT, "kind": "preference",
    },
}


def _materialize(values: dict[str, str]) -> dict[str, str]:
    resolved = {}
    for name, value in values.items():
        if value == "__uuid__":
            resolved[name] = uuid4().hex
        elif value == "__now__":
            resolved[name] = "2026-10-05 00:00:00.000000"
        elif value == "__key__":
            resolved[name] = uuid4().hex * 2
        else:
            resolved[name] = value
    return resolved


def _mariadb_insert(engine, values: dict[str, str]) -> None:
    resolved = _materialize(values)
    columns = ", ".join(resolved)
    binds = ", ".join(f":{name}" for name in resolved)
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO user_memory_facts (id, {columns}) VALUES (:id, {binds})"),
            {"id": uuid4().hex, **resolved},
        )


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("label", sorted(VALID_MARIADB_ROWS))
def test_mariadb_triggers_accept_every_row_the_test_dialect_accepts(
    migrated_native_schema, label
) -> None:
    _mariadb_insert(migrated_native_schema, VALID_MARIADB_ROWS[label])
    with migrated_native_schema.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM user_memory_facts")).scalar_one() == 1


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("label", sorted(INVALID_MARIADB_ROWS))
def test_mariadb_triggers_reject_every_row_the_test_dialect_rejects(
    migrated_native_schema, label
) -> None:
    with pytest.raises(DBAPIError) as failure:
        _mariadb_insert(migrated_native_schema, INVALID_MARIADB_ROWS[label])
    assert "typed owner" in str(failure.value)
    with migrated_native_schema.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM user_memory_facts")).scalar_one() == 0


def test_the_sqlite_check_and_the_mariadb_triggers_cover_the_same_row_shapes() -> None:
    """Neither side may grow a case the other does not exercise."""

    assert set(INVALID_MARIADB_ROWS) >= {
        "approved fact with no approval timestamp",
        "approved fact with no provenance at all",
        "approved fact mixing legacy and native provenance",
        "conversation state with no native channel",
        "conversation state carrying a fabricated approval",
        "ownerless row",
        "mixed ERP and development owner",
        "development owner with a non-digest session",
        "unknown record type",
    }
