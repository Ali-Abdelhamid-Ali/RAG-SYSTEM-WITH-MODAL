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
    expected_tables = {"rag_chat_jobs", "user_memory_facts", "message_feedback", "retrieval_results"}
    assert expected_tables <= set(inventory["models"])
    # M8.2 (2026-10-12): the pure logging tables have no model any more.
    assert {"model_runs", "chat_events", "training_examples", "rag_library_audit"}.isdisjoint(inventory["models"])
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
    # ``Orchestration/retriever.py`` was the example here, and the
    # ``backend_client.FileCatalog`` port the protocol example; both were
    # deleted as orphans on 2026-10-06 (see the absence check below).
    # ``scr/stores/documents/chunker.py`` was the excluded example until it was
    # found live and classified (2026-10-06).  The BGE embedding serving tree
    # was the next example until the unused-code pass deleted it (2026-10-11);
    # what remains of the reranker tree is what ``RAG_ONLY_PATH_PARTS`` still
    # excludes.
    assert any(item["path"] == "scr/stores/documents/chunker.py" and item["scope"] == "non_rag" for item in inventory["source_files"])
    assert any(
        item["path"].startswith("scr/gpu_modal/bge_reranker_v2_m3_inference/") and item["scope"] == "excluded_rag_runtime"
        for item in inventory["source_files"]
    )
    recorder_ports = [
        symbol for symbol in inventory["symbols"]
        if symbol["path"] == "scr/integrations/model_telemetry.py" and symbol["qualname"].startswith("ModelRunRecorder.")
    ]
    assert recorder_ports and {symbol["test_disposition"] for symbol in recorder_ports} == {"not_applicable_protocol_member"}
    # ``crud/messages.py`` used to be the example here; it was deleted with the
    # legacy (non-native) persistence mode.  The retired ORM model it wrote
    # survives, still classified as retired, only because ``alembic/env.py``
    # imports it by name.
    retired = [
        symbol for symbol in inventory["symbols"]
        if symbol["path"] == "scr/DB/models/messages.py"
    ]
    assert retired and {symbol["test_disposition"] for symbol in retired} == {"retired_legacy_projection"}
    assert not any(
        item["path"] in {
            "scr/DB/crud/chat.py", "scr/DB/crud/messages.py", "scr/DB/crud/chat_resources.py",
            "scr/DB/crud/dev_session.py", "scr/integrations/local_dev_chat.py",
            "scr/integrations/local_chat_orchestration.py", "scr/integrations/local_analytics_service.py",
            "tools/live_local_chat_flow.py",
            # Orphaned once the legacy RAG controller path was retired; deleted 2026-10-06.
            "scr/stores/Orchestration/retriever.py", "scr/stores/Orchestration/graph_state.py",
            "scr/stores/vectordb/vectordbenums.py", "scr/stores/vectordb/vectordbinterface.py",
            "scr/stores/vectordb/vectordbprovidorefactory.py",
            "scr/stores/vectordb/providers/Qdrantdbprovider.py",
            "scr/stores/embeddings/embeddingprovidorfactory.py",
            "scr/stores/rerankers/reranker_factory.py", "scr/stores/access/request_context.py",
        }
        for item in inventory["source_files"]
    )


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



def test_every_authored_behavior_key_names_a_symbol_the_inventory_still_finds() -> None:
    """A mapping whose source symbol was renamed or deleted is silent evidence.

    The test-side check above proves each mapped *test* exists; this is its
    complement for the *key*.  ``_disposition`` looks a symbol up by exact
    ``path:qualname``, so a stale key (a renamed method, a file key in the
    symbol table) never matches anything, never fails, and leaves the real
    symbol reported as planned while the mapping reads as coverage.  File-level
    evidence belongs in ``authored_module_tests``, whose keys must be files.
    """

    inventory = build_inventory()
    project_root = Path(__file__).resolve().parents[2]
    found = {f"{symbol['path']}:{symbol['qualname']}" for symbol in inventory["symbols"]}
    mapped = set(inventory["authored_behavior_tests"])
    assert mapped, "no authored behavior mappings at all: the check would pass vacuously"
    stale = sorted(mapped - found)
    assert stale == [], f"AUTHORED_BEHAVIOR_TESTS keys naming no inventoried symbol: {stale}"
    for path in inventory["authored_module_tests"]:
        assert ":" not in path and (project_root / path).is_file(), f"authored module key is not a file: {path}"


def test_inventory_separately_plans_non_python_artifact_contracts_without_reading_runtime_secrets() -> None:
    inventory = build_inventory()
    artifacts = inventory["artifacts"]
    assert artifacts
    assert {artifact["classification"] for artifact in artifacts} >= {"container_composition"}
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


# ---------------------------------------------------------------------------
# P1: classification must not silently degrade, and the walker must see imports.
# ---------------------------------------------------------------------------


def test_no_source_path_is_unclassified() -> None:
    """`classification()` falling through is a failure, not a quiet default.

    Before P1, 47 of 210 inventoried files returned ``"unclassified"`` and no
    test noticed, so moving a file degraded its classification with no signal.
    A new path must be classified in ``CLASSIFICATION_BY_PREFIX`` (or excluded
    by ``RAG_ONLY_PATH_PARTS``) in the same change that adds it.
    """
    from test.inventory.non_rag_inventory import classification

    inventory = build_inventory()
    assert inventory["unclassified_paths"] == [], (
        "these paths fall through CLASSIFICATION_BY_PREFIX: "
        + ", ".join(inventory["unclassified_paths"])
    )
    assert all(symbol["classification"] != "unclassified" for symbol in inventory["symbols"])
    # The sentinel still exists, so a genuinely unknown path is reported rather
    # than crashing the generator that has to report it.
    assert classification("scr/does_not_exist/anything.py") == "unclassified"


def test_every_source_path_maps_to_exactly_one_target_business_slice() -> None:
    """The P5 move must be a path rename in the map, not a reclassification."""
    from test.inventory.non_rag_inventory import ALL_MODULES, module_for_path

    inventory = build_inventory()
    by_path = inventory["module_map"]["by_path"]
    assert len(by_path) == len(inventory["source_files"])
    assert set(by_path.values()) <= set(ALL_MODULES)
    assert inventory["unmapped_module_paths"] == []
    assert module_for_path("scr/DB/schemas/native_library.py") == "library"
    assert module_for_path("scr/integrations/raven_multimodal.py") == "raven"
    assert module_for_path("scr/main.py") == "composition_root"
    assert module_for_path("scr/gpu_modal/gateway/app.py") == "gpu_service"


def test_the_walker_resolves_imports_including_the_worst_recorded_violation() -> None:
    """AST import detection, proved against a specific known-bad edge."""
    from test.inventory.non_rag_inventory import collect_import_edges

    edges = collect_import_edges()
    assert len(edges) > 500
    poisoned = [
        edge for edge in edges
        if edge.path == "scr/DB/schemas/native_library.py"
        and edge.target_dotted == "scr.integrations.raven_multimodal"
    ]
    assert poisoned, "the DB -> integrations edge that poisons the whole DB package"
    assert poisoned[0].source_module == "library"
    assert poisoned[0].target_module == "raven"
    assert poisoned[0].in_function is False


def test_the_walker_counts_function_body_imports_a_runtime_tool_cannot_see() -> None:
    from test.inventory.non_rag_inventory import collect_import_edges

    edges = collect_import_edges()
    in_function = [edge for edge in edges if edge.in_function]
    # Every one of these is a hand-broken import cycle. The count is the
    # measurement this phase exists to establish; it must stay visible.
    # Measured 192 on 2026-10-06, after retiring the legacy (non-native)
    # persistence mode removed its in-function repository imports (it was
    # above 200 before).  The floor is an anti-vacuity guard for the walker,
    # not a target: a legitimate removal lowers the count.  P4 (2026-10-06)
    # hoisted 53 of them -- the redundant re-imports of modules already
    # imported at file top, and the intra-slice ones no cycle required --
    # leaving 124 (scr/ only: 116), so the floor moved from 150 to 100.
    # The analytics pass (2026-10-11, ق-ل) removed 12 more (112 -> 100): the
    # metadata routes and the two answering services now import their
    # same-slice writers at module top.  The floor moved to 80.  The cost
    # removal (2026-11-01) deleted three more (the evaluation-budget imports
    # in the gateway and the chat service): 79.  The floor moved to 70.
    assert len(in_function) > 70
    assert any(edge.path.startswith("scr/DB/") for edge in in_function)
    measurements = build_inventory()["import_measurements"]
    assert measurements["in_function_first_party_imports"] == len(in_function)
    assert measurements["in_function_first_party_imports_scr_only"] == len(
        [edge for edge in in_function if edge.path.startswith("scr/")]
    )


def test_the_measured_package_cycles_exclude_the_separately_deployed_gpu_tree() -> None:
    """`scr/gpu_modal/**` is not part of the monolith; a cycle through it is not a defect here.

    The one it had (the gateway's in-function import of the evaluation budget)
    went with the cost removal on 2026-11-01.
    """
    cycles = build_inventory()["import_measurements"]["cycles"]
    physical = {tuple(pair) for pair in cycles["physical_all"]}
    monolith = {tuple(pair) for pair in cycles["monolith"]}
    assert not any("scr.gpu_modal" in pair for pair in monolith)
    assert ("scr.observability", "scr.operational_metrics") not in monolith
    assert monolith < physical
    assert cycles["monolith_count"] == len(monolith)


def test_the_inventory_publishes_the_boundary_ledger_without_claiming_it_is_fixed() -> None:
    from test.inventory.non_rag_inventory import BOUNDARY_RULES

    ledger = build_inventory()["boundary_violation_ledger"]
    assert set(ledger["contracts"]) == set(BOUNDARY_RULES)
    assert ledger["enforced_rule"] == "per_contract_count_may_never_increase"
    assert ledger["total"] == sum(c["count"] for c in ledger["contracts"].values())


def test_quota_inventory_tracks_the_atomic_acceptance_boundary() -> None:
    mappings = build_inventory()["authored_behavior_tests"]
    key = "scr/integrations/frappe_rest/inbox_runtime.py:NativeJobInboxAcceptor.accept"
    mapped = mappings[key]
    assert "test/scr/integrations/frappe_rest/test_inbox_runtime.py::test_quota_crosses_acceptance_boundary_without_a_separate_count" in mapped
    assert "test/scr/integrations/frappe_rest/test_inbox_runtime.py::test_atomic_quota_refusal_is_the_existing_fixed_notice" in mapped
    assert "scr/integrations/frappe_rest/inbox_runtime.py:NativeJobInboxAcceptor._over_limit" not in mappings
