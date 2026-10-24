"""Static bridge dependency contract; imports no Frappe or application settings."""
import ast
import json
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
SOURCE = BASE / "raven_chat_bridge"


def _validate_dependencies(source, contract):
    # Export-generated identity is data: require a single literal assignment,
    # so it cannot become an unowned runtime implementation or import escape.
    metadata = source / "source_revision.py"
    if metadata.exists():
        body = ast.parse(metadata.read_bytes()).body
        assert (len(body) == 1 and isinstance(body[0], ast.Assign)
                and len(body[0].targets) == 1 and isinstance(body[0].targets[0], ast.Name)
                and body[0].targets[0].id == "REVISION"), "nonliteral generated provenance"
        try:
            revision = ast.literal_eval(body[0].value)
        except (ValueError, TypeError) as error:
            raise AssertionError("nonliteral generated provenance") from error
        assert isinstance(revision, dict) and revision.get("schema") == "raven-app-source/1", "invalid generated provenance"
    owners = [module for modules in contract["module_groups"].values() for module in modules]
    expected_paths = {module + ".py" for module in owners} | {"__init__.py", "raven_chat_bridge/__init__.py", "source_revision.py"}
    runtime_paths = {str(path.relative_to(source)) for path in source.rglob("*.py") if "__pycache__" not in path.parts}
    assert runtime_paths <= expected_paths | set(contract.get("doctype_modules", [])), ("unowned runtime path", runtime_paths - expected_paths)
    for shim in ("__init__.py", "raven_chat_bridge/__init__.py"):
        path = source / shim
        if path.exists():
            assert all(isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) for node in ast.parse(path.read_text()).body), ("nontrivial unowned shim", shim)
    actual = {p.stem for p in source.glob("*.py") if p.stem not in {"__init__", "source_revision"}}
    assert len(owners) == len(set(owners))
    assert set(owners) == actual == set(contract["allowed_internal_dependencies"])
    for module in actual:
        internal = set()
        for node in ast.walk(ast.parse((source / (module + ".py")).read_text())):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("scr", "fastapi", "modal")), module
                if node.level == 1:
                    internal.update([node.module.split(".")[0]] if node.module else [a.name for a in node.names])
                elif node.module == "raven_chat_bridge":
                    internal.update(a.name for a in node.names)
                elif (node.module or "").startswith("raven_chat_bridge."):
                    internal.add(node.module.split(".")[1])
            elif isinstance(node, ast.Import):
                assert not any(a.name.split(".")[0] in {"scr", "fastapi", "modal"} for a in node.names), module
                internal.update(a.name.split(".")[1] for a in node.names if a.name.startswith("raven_chat_bridge."))
        assert internal <= set(contract["allowed_internal_dependencies"][module]), ("undeclared dependency", module, internal)
        assert internal <= actual
    foundations = set(contract["module_groups"]["foundation"])
    for module in foundations:
        assert set(contract["allowed_internal_dependencies"][module]) <= foundations


def test_every_runtime_module_has_an_owner_and_only_declared_dependencies():
    _validate_dependencies(SOURCE, json.loads((BASE / "module_boundaries.json").read_text()))


def _minimal_contract():
    return {"module_groups": {"foundation": ["pilot_scope"], "chat": ["events"]}, "allowed_internal_dependencies": {"pilot_scope": [], "events": []}}


def test_absolute_submodule_import_cannot_bypass_foundation_boundary(tmp_path):
    (tmp_path / "pilot_scope.py").write_text("from raven_chat_bridge.events import private_helper\n")
    (tmp_path / "events.py").write_text("pass\n")
    with pytest.raises(AssertionError, match="undeclared dependency"):
        _validate_dependencies(tmp_path, _minimal_contract())


def test_new_nested_runtime_module_cannot_bypass_ownership(tmp_path):
    (tmp_path / "pilot_scope.py").write_text("pass\n")
    (tmp_path / "events.py").write_text("pass\n")
    nested = tmp_path / "hidden"
    nested.mkdir()
    (nested / "escape.py").write_text("from raven_chat_bridge.events import private_helper\n")
    with pytest.raises(AssertionError, match="unowned runtime path"):
        _validate_dependencies(tmp_path, _minimal_contract())


def test_browser_adapter_is_removed_and_session_viewer_never_persists_plaintext():
    assert not (SOURCE / 'public/js/browser_auth.js').exists()
    text = (SOURCE / 'public/js/assistant.js').read_text()
    assert 'localStorage' not in text and 'sessionStorage' not in text and 'innerHTML' not in text
    assert 'answer.textContent = result.answer' in text
    assert 'view_answer' in text and 'open_assistant' in text


def test_endpoint_inventory_matches_every_actual_public_signature_and_policy():
    contract = json.loads((BASE / "endpoint_contracts.json").read_text())
    actual = {}
    for path in SOURCE.glob("*.py"):
        for node in ast.parse(path.read_text()).body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decorator = next((item for item in node.decorator_list if isinstance(item, ast.Call) and ast.unparse(item.func) == "frappe.whitelist"), None)
            if decorator is None:
                continue
            options = {item.arg: ast.literal_eval(item.value) for item in decorator.keywords}
            actual["raven_chat_bridge." + path.stem + "." + node.name] = (ast.unparse(node.args), options.get("methods", []), options.get("allow_guest", False), ast.unparse(node.returns) if node.returns else None)
    recorded = {row["endpoint"]: (row["input_signature"], row["http_methods"], row["allow_guest"], row["output_type"]) for row in contract["endpoints"]}
    assert actual == recorded
    assert contract["endpoint_count"] == len(recorded)


def test_package_marker_cannot_become_an_unowned_import_escape(tmp_path):
    (tmp_path / "pilot_scope.py").write_text("pass\n")
    (tmp_path / "events.py").write_text("pass\n")
    (tmp_path / "__init__.py").write_text("from raven_chat_bridge.events import private_helper\n")
    with pytest.raises(AssertionError, match="nontrivial unowned shim"):
        _validate_dependencies(tmp_path, _minimal_contract())


def test_generated_provenance_cannot_become_unowned_executable_code(tmp_path):

    (tmp_path / "pilot_scope.py").write_text("pass\n")
    (tmp_path / "events.py").write_text("pass\n")
    metadata = tmp_path / "source_revision.py"
    metadata.write_text("REVISION = {'schema': 'raven-app-source/1'}\n")
    _validate_dependencies(tmp_path, _minimal_contract())
    for code in ("REVISION = dict(schema='raven-app-source/1')\n",
                 "REVISION = {}\nfrom raven_chat_bridge.events import private_helper\n"):
        metadata.write_text(code)
        with pytest.raises(AssertionError, match="nonliteral generated provenance"):
            _validate_dependencies(tmp_path, _minimal_contract())
