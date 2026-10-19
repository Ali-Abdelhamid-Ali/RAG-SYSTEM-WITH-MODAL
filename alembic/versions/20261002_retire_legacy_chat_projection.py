"""Retire empty legacy ``chats`` and ``messages`` projections.

This irreversible cutover is deliberately narrow.  It runs only after native
Raven provenance is available and refuses to proceed unless both projection
tables and every retained legacy reference are empty.  It does not delete or
alter native rows, Raven/Frappe tables, or the nullable legacy UUID columns in
the seven retained tables.
"""

from __future__ import annotations

import os

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name


revision = "20261002_retire_legacy_chat"
down_revision = "20261001_raven_source_revision"
branch_labels = None
depends_on = None


_LEGACY_TABLES = ("chats", "messages")

# These are the only foreign-key edges this revision is authorized to remove.
# The UUID columns remain as nullable historical fields, but no longer point
# at a table that will be absent after the cutover.
_EXPECTED_LEGACY_FKS = {
    ("messages", "chat_id", "chats"),
    ("chat_events", "chat_id", "chats"),
    ("message_feedback", "chat_id", "chats"),
    ("message_feedback", "message_id", "messages"),
    ("model_runs", "chat_id", "chats"),
    ("model_runs", "triggering_message_id", "messages"),
    ("model_runs", "answer_message_id", "messages"),
    ("retrieval_results", "chat_id", "chats"),
    ("retrieval_results", "query_message_id", "messages"),
    ("training_examples", "chat_id", "chats"),
    ("training_examples", "question_message_id", "messages"),
    ("training_examples", "answer_message_id", "messages"),
    ("user_memory_facts", "source_chat_id", "chats"),
    ("user_memory_facts", "source_message_id", "messages"),
}


def _table_exists(bind, table: str) -> bool:
    return sa.inspect(bind).has_table(table)


def _count(bind, table: str, predicate: str = "1=1") -> int:
    return int(bind.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE {predicate}")).scalar_one())


def _legacy_foreign_keys(bind) -> dict[tuple[str, str, str], str]:
    """Read every inbound reference in this schema, not only known tables."""

    discovered: dict[tuple[str, str, str], str] = {}
    rows = bind.execute(
        sa.text(
            "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, CONSTRAINT_NAME "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE REFERENCED_TABLE_SCHEMA = DATABASE() "
            "AND REFERENCED_TABLE_NAME IN ('chats', 'messages')"
        )
    ).mappings()
    current_schema = str(bind.execute(sa.text("SELECT DATABASE()")).scalar_one())
    for row in rows:
        if str(row["TABLE_SCHEMA"]) != current_schema:
            raise RuntimeError(
                f"external schema {row['TABLE_SCHEMA']!r} still references legacy projections"
            )
        table = str(row["TABLE_NAME"])
        column = str(row["COLUMN_NAME"])
        referred = str(row["REFERENCED_TABLE_NAME"])
        name = str(row["CONSTRAINT_NAME"])
        key = (table, column, referred)
        if key in discovered:
            raise RuntimeError(f"unexpected compound legacy foreign key {name!r} on {table!r}")
        discovered[key] = name
    return discovered


def _assert_no_legacy_rows_or_references(bind) -> None:
    for table in _LEGACY_TABLES:
        if _count(bind, table):
            raise RuntimeError(f"cannot retire legacy {table}: rows remain")
    for table, column, _ in sorted(_EXPECTED_LEGACY_FKS):
        if _count(bind, table, f"{column} IS NOT NULL"):
            raise RuntimeError(f"cannot retire legacy projections: {table}.{column} still has values")


def _assert_expected_foreign_key_graph(bind) -> dict[tuple[str, str, str], str]:
    discovered = _legacy_foreign_keys(bind)
    expected = set(_EXPECTED_LEGACY_FKS)
    actual = set(discovered)
    if actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise RuntimeError(
            f"legacy foreign-key graph differs from the reviewed cutover; missing={missing!r} unexpected={unexpected!r}"
        )
    return discovered


def _assert_no_retained_trigger_mentions_legacy(bind) -> None:
    rows: Iterable[tuple[str, str, str]] = bind.execute(
        sa.text(
            "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_STATEMENT "
            "FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() "
            "AND EVENT_OBJECT_TABLE NOT IN ('chats', 'messages')"
        )
    )
    for name, table, statement in rows:
        normalized = str(statement).lower()
        if "chats" in normalized or "messages" in normalized:
            raise RuntimeError(f"retained trigger {name!r} on {table!r} mentions a legacy projection")


def upgrade() -> None:
    bind = op.get_bind()
    # The drop must be named explicitly by an isolated native deployment.  A
    # normal ``upgrade head`` against a legacy-capable database is never
    # sufficient authorization, even if its projections happen to be empty.
    if os.getenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise RuntimeError("legacy projection retirement requires native persistence mode")
    if os.getenv("RAVEN_LEGACY_PROJECTION_RETIRE", "") != "1":
        raise RuntimeError("legacy projection retirement requires RAVEN_LEGACY_PROJECTION_RETIRE=1")
    # Keep every name within the historical RAG-owned allowlist.  That list is
    # intentionally broader than active metadata so fresh historical upgrades
    # remain valid after this revision.
    chats, messages = (owned_table_name(table) for table in _LEGACY_TABLES)
    if not _table_exists(bind, chats) and not _table_exists(bind, messages):
        # A previously completed, interrupted deployment may re-enter before
        # Alembic stamps the revision.  Refuse a half-drop instead of guessing.
        return
    if not _table_exists(bind, chats) or not _table_exists(bind, messages):
        raise RuntimeError("legacy projection tables are only partially present")

    _assert_no_legacy_rows_or_references(bind)
    foreign_keys = _assert_expected_foreign_key_graph(bind)
    _assert_no_retained_trigger_mentions_legacy(bind)

    # No FK checks are disabled and no CASCADE drop is used.  Each reviewed
    # edge is removed explicitly before the two empty projection tables.
    for key in sorted(foreign_keys):
        table, _, _ = key
        op.drop_constraint(foreign_keys[key], table, type_="foreignkey")
    op.drop_table(messages)
    op.drop_table(chats)


def downgrade() -> None:
    raise RuntimeError(
        "legacy projections are intentionally not recreated by downgrade; restore the scoped pre-cutover backup instead"
    )
