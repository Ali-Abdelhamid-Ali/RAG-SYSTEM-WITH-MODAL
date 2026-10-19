"""``tools/setup_langgraph_memory.py``: explicit, add-only checkpoint schema setup.

Mirror of the tool (``test/inventory/non_rag_inventory.py``'s 1:1 rule).  The
database settings, session factory and checkpointer are replaced by in-process
fakes, so nothing here reads settings, opens a connection or touches a schema.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

import tools.setup_langgraph_memory as tool

ROOT = Path(__file__).resolve().parents[2]


class _Engine:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def dispose(self) -> None:
        self._events.append("dispose")


def _install(monkeypatch: pytest.MonkeyPatch, *, ready_error: Exception | None = None) -> list[str]:
    events: list[str] = []
    settings = object()
    factory = type("Factory", (), {"kw": {"bind": _Engine(events)}})()

    def from_environment():
        events.append("settings")
        return settings

    def create_session_factory(value):
        assert value is settings
        events.append("factory")
        return factory

    class Checkpoints:
        def __init__(self, session_factory) -> None:
            assert session_factory is factory
            events.append("checkpoints")

        def setup(self) -> None:
            events.append("setup")

        def check_ready(self) -> None:
            events.append("check_ready")
            if ready_error is not None:
                raise ready_error

    monkeypatch.setattr(tool.DatabaseSettings, "from_environment", staticmethod(from_environment))
    monkeypatch.setattr(tool, "create_session_factory", create_session_factory)
    monkeypatch.setattr(tool, "NativeMySQLCheckpoints", Checkpoints)
    return events


def test_default_mode_only_verifies_and_never_installs(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    events = _install(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["setup_langgraph_memory.py"])

    tool.main()

    assert events == ["settings", "factory", "checkpoints", "check_ready", "dispose"]
    assert json.loads(capsys.readouterr().out) == {"langgraph_checkpoint_schema": "ready", "applied": False}


def test_apply_installs_the_checkpointer_tables_before_verifying_them(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    events = _install(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["setup_langgraph_memory.py", "--apply"])

    tool.main()

    assert events == ["settings", "factory", "checkpoints", "setup", "check_ready", "dispose"]
    assert json.loads(capsys.readouterr().out) == {"langgraph_checkpoint_schema": "ready", "applied": True}


def test_a_failed_readiness_check_reports_nothing_and_still_disposes_the_engine(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    events = _install(monkeypatch, ready_error=RuntimeError("checkpoint tables are missing"))
    monkeypatch.setattr(sys, "argv", ["setup_langgraph_memory.py"])

    with pytest.raises(RuntimeError, match="missing"):
        tool.main()

    assert events[-1] == "dispose"
    assert "ready" not in capsys.readouterr().out


def test_unknown_arguments_are_refused_before_any_database_work(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _install(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["setup_langgraph_memory.py", "--drop"])

    with pytest.raises(SystemExit) as exit_:
        tool.main()

    assert exit_.value.code == 2
    assert events == []


def test_no_application_module_imports_the_setup_tool() -> None:
    """The docstring's rule: never called from a request path."""

    importers = []
    for path in sorted((ROOT / "scr").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                names = []
            if any(name == "tools.setup_langgraph_memory" or name.startswith("tools.setup_langgraph_memory.") for name in names):
                importers.append(str(path.relative_to(ROOT)))
    assert importers == []
