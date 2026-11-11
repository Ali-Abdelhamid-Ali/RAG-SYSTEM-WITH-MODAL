"""The retrieval oracle compares two runs case by case (plan 2026-11-11, wave 0.2)."""
from __future__ import annotations

import json
from pathlib import Path

from tools.dev.harness_eval.oracle_compare import compare_runs, gate, load_run


def _row(case: str, kept: list[str], scores: dict[str, float]) -> dict:
    return {"id": case, "rep": 0, "retrieval": {
        "kept_ids": kept,
        "rerank": [{"id": p, "relevance": v, "decision": "kept" if p in kept else "dropped"} for p, v in scores.items()],
    }}


def _write(tmp_path: Path, name: str, rows: list[dict]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_identical_runs_pass(tmp_path: Path) -> None:
    rows = [_row("a", ["p1", "p2"], {"p1": 0.9, "p2": 0.5, "p3": 0.02}), _row("b", ["q1"], {"q1": 0.7})]
    before, after = _write(tmp_path, "b.jsonl", rows), _write(tmp_path, "a.jsonl", rows)
    summary = compare_runs(load_run(before), load_run(after))
    assert summary["kept_equal_rate"] == 1.0 and summary["max_relevance_delta"] == 0.0
    assert gate(summary) == []


def test_a_candidate_crossing_the_floor_fails(tmp_path: Path) -> None:
    before = _write(tmp_path, "b.jsonl", [_row("a", ["p1"], {"p1": 0.9, "p2": 0.099})])
    after = _write(tmp_path, "a.jsonl", [_row("a", ["p1", "p2"], {"p1": 0.9, "p2": 0.101})])
    summary = compare_runs(load_run(before), load_run(after))
    assert summary["crossed_floor"] == ["a#0:p2"]
    assert any("crossed" in p for p in gate(summary)) and any("kept sets" in p for p in gate(summary))


def test_a_reordered_top_three_fails_even_when_the_set_is_equal(tmp_path: Path) -> None:
    before = _write(tmp_path, "b.jsonl", [_row("a", ["p1", "p2", "p3"], {"p1": 0.9, "p2": 0.8, "p3": 0.7})])
    after = _write(tmp_path, "a.jsonl", [_row("a", ["p2", "p1", "p3"], {"p1": 0.8, "p2": 0.9, "p3": 0.7})])
    summary = compare_runs(load_run(before), load_run(after))
    assert summary["kept_equal"] == 1 and summary["top3_equal"] == 0
    assert any("first three" in p for p in gate(summary))


def test_rows_without_oracle_fields_are_ignored(tmp_path: Path) -> None:
    path = _write(tmp_path, "old.jsonl", [{"id": "a", "retrieval": {"kept_relevance": [0.9]}}])
    assert load_run(path) == {}
    assert gate(compare_runs({}, {})) != []
