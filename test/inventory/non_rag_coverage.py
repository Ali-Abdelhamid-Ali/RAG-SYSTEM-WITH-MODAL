"""Merge pytest-cov JSON with the AST non-RAG test inventory.

This utility never imports application modules or executes tests.  It labels
executed lines/branches as instrumentation evidence only; explicit behavior
coverage remains the separate hand-maintained inventory mapping.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
INVENTORY_PATH = Path(__file__).with_name("non_rag_inventory.py")


def _inventory() -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("non_rag_inventory_generator", INVENTORY_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("inventory generator is unavailable")
    module = importlib.util.module_from_spec(spec)
    # dataclass resolves postponed annotations through sys.modules while the
    # AST-only generator is loading outside a package import.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.build_inventory()


def _coverage_file(coverage_files: dict[str, Any], source_path: str) -> dict[str, Any] | None:
    absolute = str((ROOT / source_path).resolve())
    return coverage_files.get(absolute) or coverage_files.get(source_path)


def build_coverage_report(
    coverage_payload: dict[str, Any],
    *,
    pytest_status: str,
    command_label: str,
) -> dict[str, Any]:
    """Return line/branch execution facts without making behavioral claims."""
    if pytest_status not in {"passed", "failed", "incomplete"}:
        raise ValueError("pytest_status must be passed, failed, or incomplete")
    coverage_files = coverage_payload.get("files")
    if not isinstance(coverage_files, dict):
        raise ValueError("coverage JSON must contain a files object")
    inventory = _inventory()
    symbols_by_path: dict[str, list[dict[str, Any]]] = {}
    for symbol in inventory.get("symbols", []):
        if symbol.get("kind") == "function":
            symbols_by_path.setdefault(symbol["path"], []).append(symbol)

    function_totals = {
        "executed_line_in_lexical_span_not_call_proof": 0,
        "no_executed_line_in_lexical_span": 0,
        "not_measured": 0,
    }

    def function_execution(path: str, executed_lines: set[int] | None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for symbol in symbols_by_path.get(path, []):
            if executed_lines is None:
                state = "not_measured"
                observed: list[int] = []
            else:
                start = int(symbol["line"])
                end = int(symbol.get("end_line", start))
                observed = sorted(line for line in executed_lines if start <= line <= end)
                state = (
                    "executed_line_in_lexical_span_not_call_proof"
                    if observed else "no_executed_line_in_lexical_span"
                )
            function_totals[state] += 1
            rows.append({
                "qualname": symbol["qualname"],
                "line": symbol["line"],
                "end_line": symbol.get("end_line", symbol["line"]),
                "execution": state,
                "executed_lines_in_symbol": observed,
                "interpretation": "lexical-span line evidence only; not proof the callable itself was invoked",
                "behavior_disposition": symbol["test_disposition"],
            })
        return rows

    rows: list[dict[str, Any]] = []
    for source in inventory["source_files"]:
        path = source["path"]
        if source["scope"] in {"excluded_rag_runtime", "deferred_load"}:
            continue
        measured = _coverage_file(coverage_files, path)
        if measured is None:
            rows.append({
                "path": path,
                "measurement": "not_measured",
                "function_execution": function_execution(path, None),
                "behavior_evidence": "see authored_behavior_tests mapping; no coverage inference",
            })
            continue
        summary = measured.get("summary") if isinstance(measured.get("summary"), dict) else {}
        rows.append({
            "path": path,
            "measurement": "executed" if pytest_status == "passed" else "partial_failed_run",
            "executed_lines": measured.get("executed_lines", []),
            "missing_lines": measured.get("missing_lines", []),
            "executed_branches": measured.get("executed_branches", []),
            "missing_branches": measured.get("missing_branches", []),
            "summary": {
                key: summary[key]
                for key in ("covered_lines", "num_statements", "covered_branches", "num_branches", "percent_covered")
                if key in summary
            },
            "function_execution": function_execution(path, set(measured.get("executed_lines", []))),
            "behavior_evidence": "line/branch execution is not a behavioral assertion",
        })
    return {
        "format": 1,
        "scope": "non-rag-pytest-cov-execution",
        "pytest_status": pytest_status,
        "command_label": command_label,
        "execution_claim": (
            "measured pytest-cov line/branch execution; it does not establish functional correctness, "
            "column completeness, security authorization, or live-provider evidence"
        ),
        "behavior_mapping": inventory["authored_behavior_tests"],
        "function_execution_totals": function_totals,
        "files": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--coverage-json", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pytest-status", required=True, choices=("passed", "failed", "incomplete"))
    parser.add_argument("--command-label", default="pytest-cov non-RAG suite")
    args = parser.parse_args()
    payload = json.loads(args.coverage_json.read_text(encoding="utf-8"))
    report = build_coverage_report(payload, pytest_status=args.pytest_status, command_label=args.command_label)
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
