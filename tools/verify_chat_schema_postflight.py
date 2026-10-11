"""Read-only postflight check for the retained native assistant schema.

It inspects only assistant-table metadata and the RAG Alembic version.  It
never selects user, Raven, chat, message, fact, or prompt content.
"""

from __future__ import annotations

from pathlib import Path
import sys

from sqlalchemy import inspect, text

# Permit the documented direct invocation from the repository root without
# relying on an ambient PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_database_engine
from scr.integrations.raven_persistence import (
    _COMPATIBLE_NATIVE_SCHEMA_REVISIONS,
    _REQUIRED_NATIVE_SCHEMA,
    _REQUIRED_NATIVE_SCHEMA_REVISION,
)


# Reuse the readiness contract used by the native runtime rather than copying
# a second column/head list into an operational verifier.
EXPECTED_REVISION = _REQUIRED_NATIVE_SCHEMA_REVISION
# Native answers now durably write the decision column required by this head.
# An earlier schema must fail before a worker accepts generation work.
COMPATIBLE_REVISIONS = _COMPATIBLE_NATIVE_SCHEMA_REVISIONS
REQUIRED_COLUMNS = {
    table: set(columns)
    for table, columns in _REQUIRED_NATIVE_SCHEMA.items()
}
RETIRED_LEGACY_TABLES = frozenset({"chats", "messages"})
REQUIRED_INDEXES = {
    "user_memory_facts": {"uq_user_memory_facts_raven_provenance_key", "ix_user_memory_facts_raven_owner_channel"},
    "model_runs": {"uq_model_runs_raven_provenance_key", "ix_model_runs_raven_owner_started"},
    "chat_events": {"uq_chat_events_raven_provenance_key"},
    "message_feedback": {"uq_message_feedback_raven_provenance_key"},
    "retrieval_results": {"uq_retrieval_results_raven_provenance_key"},
    "training_examples": {"uq_training_examples_raven_provenance_key"},
}


TRIGGERS = {
    "rag_memory_facts_owner_insert": "INSERT",
    "rag_memory_facts_owner_update": "UPDATE",
    "rag_model_runs_provenance_insert": "INSERT",
    "rag_model_runs_provenance_update": "UPDATE",
    "rag_chat_events_provenance_insert": "INSERT",
    "rag_chat_events_provenance_update": "UPDATE",
    "rag_message_feedback_provenance_insert": "INSERT",
    "rag_message_feedback_provenance_update": "UPDATE",
    "rag_retrieval_results_provenance_insert": "INSERT",
    "rag_retrieval_results_provenance_update": "UPDATE",
    "rag_training_examples_provenance_insert": "INSERT",
    "rag_training_examples_provenance_update": "UPDATE",
}
PROVENANCE_TRIGGER_TABLES = {
    name: table
    for table in (
        "model_runs",
        "chat_events",
        "message_feedback",
        "retrieval_results",
        "training_examples",
    )
    for name in (f"rag_{table}_provenance_insert", f"rag_{table}_provenance_update")
}


def _matches_owner_trigger(row: dict[str, object], event: str) -> bool:
    statement = "".join(str(row["ACTION_STATEMENT"]).upper().split())
    required = (
        "NEW.USER_IDISNOTNULL",
        "NEW.APPROVED_BY_USER_IDISNOTNULL",
        "NEW.DEV_SESSION_IDISNULL",
        "NEW.USER_IDISNULL",
        "NEW.APPROVED_BY_USER_IDISNULL",
        "NEW.DEV_SESSION_IDISNOTNULL",
        "LENGTH(NEW.DEV_SESSION_ID)=64",
        "SIGNALSQLSTATE'45000'",
    )
    return (
        row["ACTION_TIMING"] == "BEFORE"
        and row["EVENT_MANIPULATION"] == event
        and row["EVENT_OBJECT_TABLE"] == "user_memory_facts"
        and all(token in statement for token in required)
    )


def main() -> None:
    engine = create_database_engine(DatabaseSettings.from_environment())
    try:
        with engine.connect() as connection:
            inspector = inspect(connection)
            revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one_or_none()
            if revision not in COMPATIBLE_REVISIONS:
                raise RuntimeError("native assistant migration head is not current")
            print(f"revision={revision}")
            if not inspector.has_table("tabUser"):
                raise RuntimeError("required ERP tabUser metadata table is missing")
            for table in RETIRED_LEGACY_TABLES:
                if inspector.has_table(table):
                    raise RuntimeError(f"retired legacy projection {table} is still present")
            for table, required in REQUIRED_COLUMNS.items():
                actual = {column["name"] for column in inspector.get_columns(table)}
                missing = required - actual
                if missing:
                    raise RuntimeError(f"required owned columns are missing from {table}")
                print(f"table={table} columns_ok={len(required)}")

            for table, required in REQUIRED_INDEXES.items():
                actual = {index["name"] for index in inspector.get_indexes(table)}
                missing = required - actual
                if missing:
                    raise RuntimeError(f"required native indexes are missing from {table}")
                print(f"table={table} indexes_ok={len(required)}")

            for name, event in TRIGGERS.items():
                row = connection.execute(
                    text(
                        "SELECT ACTION_TIMING, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_STATEMENT "
                        "FROM information_schema.TRIGGERS "
                        "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name"
                    ),
                    {"name": name},
                ).mappings().one_or_none()
                if row is None:
                    raise RuntimeError(f"required trigger {name} is missing")
                details = dict(row)
                if name.startswith("rag_memory_facts_"):
                    valid = _matches_owner_trigger(details, event)
                else:
                    statement = "".join(str(details["ACTION_STATEMENT"]).upper().split())
                    table = PROVENANCE_TRIGGER_TABLES[name]
                    valid = (
                        details["ACTION_TIMING"] == "BEFORE"
                        and details["EVENT_MANIPULATION"] == event
                        and details["EVENT_OBJECT_TABLE"] == table
                        and "SIGNALSQLSTATE'45000'" in statement
                        and "RAVEN_PROVENANCE_KEY" in statement
                    )
                if not valid:
                    raise RuntimeError(f"required trigger {name} differs")
                print(f"trigger={name} verified")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
