from __future__ import annotations

from contextlib import AbstractContextManager
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = ROOT / "tools" / "verify_chat_schema_postflight.py"


def _tool_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_chat_schema_postflight_test_target", TOOL_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _owner_trigger(event: str = "INSERT") -> dict[str, object]:
    return {
        "ACTION_TIMING": "BEFORE",
        "EVENT_MANIPULATION": event,
        "EVENT_OBJECT_TABLE": "user_memory_facts",
        "ACTION_STATEMENT": (
            "BEGIN IF (NEW.USER_ID IS NOT NULL AND NEW.APPROVED_BY_USER_ID IS NOT NULL "
            "AND NEW.DEV_SESSION_ID IS NULL) OR (NEW.USER_ID IS NULL "
            "AND NEW.APPROVED_BY_USER_ID IS NULL AND NEW.DEV_SESSION_ID IS NOT NULL "
            "AND LENGTH(NEW.DEV_SESSION_ID) = 64) THEN SIGNAL SQLSTATE '45000'; END IF; END"
        ),
    }


class _Result:
    def __init__(self, *, scalar=None, mapping=None) -> None:
        self._scalar = scalar
        self._mapping = mapping

    def scalar_one_or_none(self):
        return self._scalar

    def mappings(self):
        return self

    def one_or_none(self):
        return self._mapping


class _Inspector:
    def __init__(
        self,
        module: ModuleType,
        *,
        missing_column: tuple[str, str] | None = None,
        present_legacy_table: str | None = None,
    ) -> None:
        self._module = module
        self._missing_column = missing_column
        self._present_legacy_table = present_legacy_table

    def has_table(self, table: str) -> bool:
        if table.startswith("tab"):
            raise AssertionError("ERP metadata inspection is forbidden for the owned schema")
        return table == self._present_legacy_table

    def get_columns(self, table: str):
        columns = set(self._module.REQUIRED_COLUMNS[table])
        if self._missing_column and self._missing_column[0] == table:
            columns.remove(self._missing_column[1])
        rows = [
            {"name": name, **({"nullable": True} if table == "messages" and name == "token_count" else {})}
            for name in columns
        ]
        return rows

    def get_indexes(self, table: str):
        return [{"name": name} for name in self._module.REQUIRED_INDEXES.get(table, set())]


class _Connection(AbstractContextManager):
    def __init__(self, module: ModuleType, *, revision: str, trigger_override: dict[str, object] | None = None) -> None:
        self._module = module
        self._revision = revision
        self._trigger_override = trigger_override

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return False

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if "rag_alembic_version" in sql:
            return _Result(scalar=self._revision)
        if "information_schema.TRIGGERS" in sql:
            name = parameters["name"]
            event = self._module.TRIGGERS[name]
            if name.startswith("rag_memory_facts_"):
                row = _owner_trigger(event)
            else:
                table = self._module.PROVENANCE_TRIGGER_TABLES[name]
                row = {
                    "ACTION_TIMING": "BEFORE",
                    "EVENT_MANIPULATION": event,
                    "EVENT_OBJECT_TABLE": table,
                    "ACTION_STATEMENT": "BEGIN SIGNAL SQLSTATE '45000'; RAVEN_PROVENANCE_KEY; END",
                }
            return _Result(mapping=self._trigger_override if self._trigger_override is not None else row)
        raise AssertionError(f"unexpected metadata query: {sql}")


class _Engine:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection
        self.disposed = False

    def connect(self):
        return self.connection

    def dispose(self) -> None:
        self.disposed = True


def _run_main(
    monkeypatch,
    module: ModuleType,
    *,
    revision: str | None = None,
    missing_column=None,
    present_legacy_table=None,
    trigger_override=None,
):
    engine = _Engine(_Connection(module, revision=revision or module.EXPECTED_REVISION, trigger_override=trigger_override))
    monkeypatch.setattr(module, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(module.DatabaseSettings, "from_environment", classmethod(lambda cls: object()))
    monkeypatch.setattr(
        module,
        "inspect",
        lambda connection: _Inspector(
            module,
            missing_column=missing_column,
            present_legacy_table=present_legacy_table,
        ),
    )
    return engine


def test_owner_trigger_matcher_requires_every_ownership_guard() -> None:
    module = _tool_module()
    assert module._matches_owner_trigger(_owner_trigger(), "INSERT") is True
    broken = _owner_trigger()
    broken["ACTION_STATEMENT"] = "BEGIN SIGNAL SQLSTATE '45000'; END"
    assert module._matches_owner_trigger(broken, "INSERT") is False
    assert module._matches_owner_trigger(_owner_trigger("INSERT"), "UPDATE") is False


def test_native_postflight_accepts_only_the_retained_metadata_contract(monkeypatch, capsys) -> None:
    module = _tool_module()
    engine = _run_main(monkeypatch, module)
    module.main()

    output = capsys.readouterr().out
    assert f"revision={module.EXPECTED_REVISION}" in output
    assert "table=rag_chat_jobs columns_ok=" in output
    assert "table=messages" not in output
    assert "trigger=rag_retrieval_results_provenance_insert verified" in output
    # M8.2: the dropped trace tables' triggers are no longer required.
    assert "rag_model_runs" not in output and "rag_chat_events" not in output
    assert engine.disposed is True


def test_postflight_fails_closed_for_stale_revision_and_missing_owned_column(monkeypatch) -> None:
    module = _tool_module()
    stale = _run_main(monkeypatch, module, revision="20260930_raven_native_refs")
    with pytest.raises(RuntimeError, match="native assistant migration head is not current"):
        module.main()
    assert stale.disposed is True

    missing = _run_main(monkeypatch, module, missing_column=("retrieval_results", "cited"))
    with pytest.raises(RuntimeError, match="required owned columns are missing from retrieval_results"):
        module.main()
    assert missing.disposed is True

    # A schema that still has a trace table is not the required head (M8.2).
    for table in ("model_runs", "chat_events", "training_examples", "rag_library_audit"):
        stale_trace = _run_main(monkeypatch, module, present_legacy_table=table)
        with pytest.raises(RuntimeError, match=f"retired trace table {table} is still present"):
            module.main()
        assert stale_trace.disposed is True

    legacy = _run_main(monkeypatch, module, present_legacy_table="messages")
    with pytest.raises(RuntimeError, match="retired legacy projection messages is still present"):
        module.main()
    assert legacy.disposed is True


def test_postflight_fails_closed_when_a_provenance_trigger_differs(monkeypatch) -> None:
    module = _tool_module()
    malformed = {
        "ACTION_TIMING": "AFTER",
        "EVENT_MANIPULATION": "INSERT",
        "EVENT_OBJECT_TABLE": "retrieval_results",
        "ACTION_STATEMENT": "BEGIN RAVEN_PROVENANCE_KEY; END",
    }
    engine = _run_main(monkeypatch, module, trigger_override=malformed)
    with pytest.raises(RuntimeError, match="required trigger rag_memory_facts_owner_insert differs"):
        module.main()
    assert engine.disposed is True


@pytest.mark.non_rag_mariadb
def test_native_postflight_reads_only_the_guarded_disposable_native_head(
    monkeypatch,
    migrated_native_schema,
    synthetic_mariadb_target,
    capsys,
) -> None:
    """The real verifier accepts the isolated native head without reading rows."""

    from scr.DB.config import DatabaseSettings

    module = _tool_module()
    settings = DatabaseSettings(synthetic_mariadb_target.url)
    monkeypatch.setattr(
        module.DatabaseSettings,
        "from_environment",
        classmethod(lambda cls: settings),
    )

    module.main()

    output = capsys.readouterr().out
    # The fixture upgrades to ``head``, which is now
    # ``20261016_drop_trace_tables`` (M8.2).  The verifier accepts only
    # revisions in its compatible set, which is the required head alone.
    assert "revision=20261020_student_feedback_events" in output
    assert module.COMPATIBLE_REVISIONS == frozenset({"20261020_student_feedback_events"})
    assert "table=rag_chat_jobs columns_ok=" in output
