"""Summarise a window of service logs: errors by step and code, timing per step.

Usage on the data server (plan 2026-11-10, phase 1)::

    dc logs --no-color --since 24h | python3 -m tools.ops.log_report [--json] [--slowest 20]
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from tools.ops.log_lines import parse_lines, report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.ops.log_report", description=__doc__.splitlines()[0])
    parser.add_argument("--extra", action="append", default=[], help="another log file (e.g. Modal logs)")
    parser.add_argument("--slowest", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    lines = list(parse_lines(sys.stdin))
    for path in args.extra:
        with open(path, encoding="utf-8") as handle:
            lines.extend(parse_lines(handle, default_service="gpu"))
    result = report(lines, slowest=args.slowest)
    if args.json:
        print(json.dumps({
            "lines": result.lines,
            "errors": [{"where": where, "code": code, "count": count} for (where, code), count in result.errors.most_common()],
            "stages": [{"where": s, "count": n, "p50_ms": p50, "p95_ms": p95} for s, n, p50, p95 in result.stage_table()],
            "slowest": [{"duration_ms": d, "where": w, "id": i} for d, w, i in result.slowest],
            "events": dict(result.events),
        }, ensure_ascii=False, indent=2))
        return 0
    print(f"lines: {result.lines}")
    print("\nerrors (where, code, count):")
    for (where, code), count in result.errors.most_common():
        print(f"  {where:<45} {code:<45} {count}")
    print("\nsteps (where, count, p50 ms, p95 ms):")
    for stage, count, p50, p95 in result.stage_table():
        print(f"  {stage:<45} {count:>7} {p50:>8} {p95:>8}")
    print("\nslowest:")
    for duration, where, ident in result.slowest:
        print(f"  {duration:>8} ms  {where:<45} {ident}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
