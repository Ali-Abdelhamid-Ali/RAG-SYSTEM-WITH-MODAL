from __future__ import annotations

import ast
from pathlib import Path

from test.inventory.non_rag_inventory import build_inventory


def test_inventory_is_deterministic_and_never_claims_execution() -> None:
    first = build_inventory()
    second = build_inventory()
    assert first == second
    assert first["execution_claim"] == "none; AST inventory and authored-test mapping only"
    assert len(first["symbols"]) > 300
    assert first["source_files"]
    assert all(item["mirrored_test_path"].startswith("test/") for item in first["source_files"])
    assert {symbol["execution_evidence"] for symbol in first["symbols"]} == {"not_measured"}


def test_inventory_contains_every_active_native_table_and_column_evidence_plan() -> None:
    inventory = build_inventory()
    expected_tables = {"rag_chat_jobs", "user_memory_facts", "model_runs", "chat_events", "message_feedback", "retrieval_results", "training_examples"}
    assert expected_tables <= set(inventory["models"])
    for table in expected_tables - {"retrieval_results"}:
        assert all(
            spec["planned_evidence"] in {"repository_commit_readback", "synthetic_storage_contract_or_expected_null"}
            for spec in inventory["models"][table]["columns"].values()
        )
    assert {spec["planned_evidence"] for spec in inventory["models"]["retrieval_results"]["columns"].values()} == {"schema_only_excluded_rag"}
    assert inventory["models"]["rag_chat_jobs"]["columns"]["lease_fence"]["writer_lifecycle"] == "claim_transition"
    assert inventory["models"]["user_memory_facts"]["columns"]["last_used_at"]["writer_lifecycle"] == "later_prompt_use_touch"


def test_inventory_distinguishes_authored_tests_from_planned_or_inapplicable_symbols() -> None:
    inventory = build_inventory()
    dispositions = {symbol["test_disposition"] for symbol in inventory["symbols"]}
    assert {
        "authored_behavior_test", "planned_behavior_test", "not_applicable_protocol",
        "not_applicable_protocol_member", "retired_legacy_projection", "excluded_rag_runtime",
    } <= dispositions
    assert any(symbol["qualname"].count(".") >= 2 for symbol in inventory["symbols"])
    assert any(item["path"] == "scr/stores/Orchestration/memory_store.py" and item["scope"] == "non_rag" for item in inventory["source_files"])
    assert any(item["path"] == "scr/stores/Orchestration/retriever.py" and item["scope"] == "excluded_rag_runtime" for item in inventory["source_files"])
    backend_ports = [
        symbol for symbol in inventory["symbols"]
        if symbol["path"] == "scr/stores/access/backend_client.py" and symbol["qualname"].startswith("FileCatalog.")
    ]
    assert backend_ports and {symbol["test_disposition"] for symbol in backend_ports} == {"not_applicable_protocol_member"}
    retired = [
        symbol for symbol in inventory["symbols"]
        if symbol["path"] == "scr/DB/crud/messages.py"
    ]
    assert retired and {symbol["test_disposition"] for symbol in retired} == {"retired_legacy_projection"}


def test_every_authored_behavior_mapping_names_a_declared_test_function() -> None:
    """File presence alone is never evidence for a function-level mapping."""

    inventory = build_inventory()
    project_root = Path(__file__).resolve().parents[2]
    for source_symbol, mapped in inventory["authored_behavior_tests"].items():
        test_ids = (mapped,) if isinstance(mapped, str) else mapped
        for test_id in test_ids:
            assert "::" in test_id, f"{source_symbol} has a file-only test mapping"
            test_file, test_name = test_id.split("::", 1)
            assert test_name.startswith("test_"), f"{source_symbol} must map to a test function"
            path = project_root / test_file
            assert path.is_file(), f"{source_symbol} maps to missing {test_file}"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            declared = {
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            assert test_name in declared, f"{source_symbol} maps to missing {test_id}"


def test_inventory_separately_plans_non_python_artifact_contracts_without_reading_runtime_secrets() -> None:
    inventory = build_inventory()
    artifacts = inventory["artifacts"]
    assert artifacts
    assert {artifact["classification"] for artifact in artifacts} >= {"container_composition", "frontend_patch"}
    assert all(artifact["execution_evidence"] == "not_measured" for artifact in artifacts)
    assert all(".runtime.env" not in artifact["path"] and ".service-auth" not in artifact["path"] for artifact in artifacts)
    assert any(
        artifact["path"] == "infrastructure/qdrant/compose.yaml"
        and artifact["scope"] == "excluded_rag_runtime"
        for artifact in artifacts
    )


def test_inventory_excludes_generated_distribution_copies_and_defers_load_simulations() -> None:
    inventory = build_inventory()
    paths = {item["path"] for item in inventory["source_files"]}
    assert "scr/shared/build/lib/raven_service_auth/service_auth.py" not in paths
    assert all("/build/" not in f"/{path}" and ".egg-info/" not in path for path in paths)
    assert any(
        item["path"] == "tools/loadtests/discrete_event_load_model.py" and item["scope"] == "deferred_load"
        for item in inventory["source_files"]
    )


def test_coverage_report_keeps_execution_and_behavior_evidence_separate(monkeypatch, tmp_path) -> None:
    import importlib.util

    path = Path(__file__).with_name("non_rag_coverage.py")
    spec = importlib.util.spec_from_file_location("non_rag_coverage_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_inventory", lambda: {
        "source_files": [
            {"path": "scr/example.py", "scope": "non_rag"},
            {"path": "scr/rag.py", "scope": "excluded_rag_runtime"},
        ],
        "authored_behavior_tests": {"scr/example.py:run": "test/scr/test_example.py::test_run"},
    })
    report = module.build_coverage_report(
        {"files": {str((module.ROOT / "scr/example.py").resolve()): {
            "executed_lines": [1, 2], "missing_lines": [3],
            "executed_branches": [[2, 3]], "missing_branches": [[2, 4]],
            "summary": {"covered_lines": 2, "num_statements": 3, "percent_covered": 66.7},
        }}},
        pytest_status="passed",
        command_label="synthetic fixture",
    )
    assert report["files"] == [{
        "path": "scr/example.py", "measurement": "executed", "executed_lines": [1, 2],
        "missing_lines": [3], "executed_branches": [[2, 3]], "missing_branches": [[2, 4]],
        "summary": {"covered_lines": 2, "num_statements": 3, "percent_covered": 66.7},
        "function_execution": [],
        "behavior_evidence": "line/branch execution is not a behavioral assertion",
    }]
    assert "does not establish functional correctness" in report["execution_claim"]
