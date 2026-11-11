"""Compare the retrieval of two harness runs case by case (plan 2026-11-11, wave 0.2).

Every efficiency change to search (one embedding request for all texts, a
Qdrant batch, a grouped rerank, one neighbour lookup) must leave retrieval as
it was.  Run the harness twice with ``--retrieval-only`` (before, after) and:

    .venv/bin/python tools/dev/harness_eval/oracle_compare.py BEFORE.jsonl AFTER.jsonl

The gate (plan §2 rule 2): kept sets equal in >= 99% of the cases, no change in
the first three kept ids, and no candidate crossing the relevance floor.  The
report also gives the largest relevance difference on candidates both runs
scored, and how many of them sit within that difference of the floor.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = ["compare_runs", "gate", "load_run"]

#: The production relevance floor (RAVEN_LIBRARY_MIN_RERANK_RELEVANCE, CLAUDE.md §2).
DEFAULT_FLOOR = 0.1
KEPT_EQUAL_MIN = 0.99


def load_run(path: Path) -> dict[str, dict[str, Any]]:
    """``case id -> retrieval facts`` for the rows that carry the oracle fields."""

    rows: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        retrieval = row.get("retrieval") or {}
        if "id" in row and "kept_ids" in retrieval:
            rows[f"{row['id']}#{row.get('rep', 0)}"] = retrieval
    return rows


def _relevances(retrieval: Mapping[str, Any]) -> dict[str, float]:
    return {item["id"]: float(item["relevance"]) for item in retrieval.get("rerank") or [] if "id" in item}


def compare_runs(before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]], *,
                 floor: float = DEFAULT_FLOOR) -> dict[str, Any]:
    shared = sorted(set(before) & set(after))
    kept_equal = top3_equal = 0
    crossed: list[str] = []
    max_delta = 0.0
    deltas_by_case: list[tuple[str, float]] = []
    for key in shared:
        b, a = before[key], after[key]
        if list(b.get("kept_ids") or []) == list(a.get("kept_ids") or []) or set(b.get("kept_ids") or []) == set(a.get("kept_ids") or []):
            kept_equal += 1
        if list(b.get("kept_ids") or [])[:3] == list(a.get("kept_ids") or [])[:3]:
            top3_equal += 1
        rb, ra = _relevances(b), _relevances(a)
        case_delta = 0.0
        for point in set(rb) & set(ra):
            delta = abs(rb[point] - ra[point])
            case_delta = max(case_delta, delta)
            if (rb[point] >= floor) != (ra[point] >= floor):
                crossed.append(f"{key}:{point}")
        max_delta = max(max_delta, case_delta)
        deltas_by_case.append((key, case_delta))
    near_floor = 0
    for key in shared:
        for value in _relevances(before[key]).values():
            if abs(value - floor) <= max_delta:
                near_floor += 1
    n = len(shared)
    return {
        "cases": n, "only_before": len(set(before) - set(after)), "only_after": len(set(after) - set(before)),
        "kept_equal": kept_equal, "kept_equal_rate": round(kept_equal / n, 4) if n else None,
        "top3_equal": top3_equal, "max_relevance_delta": round(max_delta, 6),
        "candidates_near_floor": near_floor, "crossed_floor": crossed,
        "worst_cases": [k for k, d in sorted(deltas_by_case, key=lambda kd: -kd[1])[:5] if d > 0],
    }


def gate(summary: Mapping[str, Any]) -> list[str]:
    problems = []
    if not summary["cases"]:
        problems.append("no shared cases with oracle fields (run both with --retrieval-only on this harness)")
        return problems
    if summary["kept_equal_rate"] < KEPT_EQUAL_MIN:
        problems.append(f"kept sets equal in {summary['kept_equal_rate']:.2%} < {KEPT_EQUAL_MIN:.0%}")
    if summary["top3_equal"] != summary["cases"]:
        problems.append(f"first three kept ids changed in {summary['cases'] - summary['top3_equal']} cases")
    if summary["crossed_floor"]:
        problems.append(f"{len(summary['crossed_floor'])} candidates crossed the relevance floor")
    return problems


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oracle_compare.py", description=__doc__.splitlines()[0])
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--floor", type=float, default=DEFAULT_FLOOR)
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = compare_runs(load_run(args.before), load_run(args.after), floor=args.floor)
    problems = gate(summary)
    print(json.dumps({**summary, "problems": problems, "passed": not problems}, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
