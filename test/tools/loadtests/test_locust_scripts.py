"""The Locust-facing files, checked by parsing -- never imported, never run.

Locust is not a project dependency, and importing a scenario file would run its
pre-flight gate.  These tests assert the structure that makes the gate
unavoidable: every scenario calls ``install`` at import, the user class has no
default host, the gates refuse with ``SystemExit``, and every script carries
the NOT EXECUTED label.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tools.loadtests import rag_workload as workload

LOADTESTS = Path(__file__).resolve().parents[3] / "tools" / "loadtests"
COMMON = LOADTESTS / "rag_locust_common.py"
SCENARIO_FILES = {name: LOADTESTS / f"locust_{name}.py" for name in workload.SCENARIOS}
LABEL = "NOT EXECUTED -- requires an approved paid allocation"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("scenario", workload.SCENARIOS)
def test_each_scenario_runs_the_gate_at_import_with_its_own_name(scenario: str) -> None:
    tree = _tree(SCENARIO_FILES[scenario])
    assigned = {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert isinstance(assigned["SCENARIO"], ast.Constant) and assigned["SCENARIO"].value == scenario
    call = assigned["PLAN"]
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "install"
    imported = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "tools.loadtests.rag_locust_common"
        for alias in node.names
    }
    assert imported == {"RagParticipant", "RagScenarioShape", "install"}


def test_the_user_class_has_no_default_host_and_one_task() -> None:
    tree = _tree(COMMON)
    (user,) = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RagParticipant"]
    assigned = {
        target.id for node in user.body if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    assert "host" not in assigned
    shapes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name.endswith("Shape")]
    assert len(shapes) == 1, "Locust refuses more than one shape class per locustfile"


def test_every_gate_refuses_with_system_exit_and_install_exits_on_refusal() -> None:
    tree = _tree(COMMON)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    for name in ("install", "_refuse"):
        raises = [node for node in ast.walk(functions[name]) if isinstance(node, ast.Raise)]
        assert any(
            isinstance(node.exc, ast.Call) and getattr(node.exc.func, "id", None) == "SystemExit" for node in raises
        ), name
    decorated = {
        name for name, node in functions.items()
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Attribute) and decorator.attr == "add_listener"
    }
    assert {"_gate_on_init", "_gate_on_start", "_summarise"} <= decorated


def test_the_common_module_never_starts_stops_or_deploys_anything() -> None:
    source = COMMON.read_text(encoding="utf-8") + "".join(path.read_text() for path in SCENARIO_FILES.values())
    for forbidden in ("subprocess", "os.system", "modal ", "import modal", "kubectl", "app stop"):
        assert forbidden not in source, forbidden


def test_every_load_test_file_and_the_readme_carry_the_not_executed_label() -> None:
    paths = [COMMON, *SCENARIO_FILES.values(), LOADTESTS / "rag_loadtest_guard.py", LOADTESTS / "rag_workload.py",
             LOADTESTS / "rag_loadtest_plan.py", LOADTESTS / "README.md"]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert LABEL in text or "NOT EXECUTED — requires an approved paid allocation" in text, path.name


def test_the_readme_states_slo_targets_only_as_decision_markers() -> None:
    text = (LOADTESTS / "README.md").read_text(encoding="utf-8")
    for marker in (
        "<DECISION REQUIRED: TTFT p95 target>",
        "<DECISION REQUIRED: inter-token latency p99 target>",
        "<DECISION REQUIRED: error rate target>",
        "<DECISION REQUIRED: think time>",
    ):
        assert marker in text
