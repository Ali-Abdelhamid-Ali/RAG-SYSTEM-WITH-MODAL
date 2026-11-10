"""Print the whole path of one request or job from the service logs.

Usage on the data server (plan 2026-11-10, phase 1)::

    source /opt/rag-assistant/ops/dc.sh
    dc logs --no-color --since 6h | python3 -m tools.ops.request_timeline --id <request_id|job_id>

Add Modal's GPU lines by appending ``modal app logs rag-query-path-inference``
output (bare JSON lines) with ``--extra <file>``.  One id is enough: the
tool follows it to the job, run and trace ids on the same lines.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from tools.ops.log_lines import parse_lines, timeline

_SHOWN = (
    "event", "stage", "job_phase", "transition", "outcome", "status", "duration_ms", "error_code",
    "error_class", "refusal_reason", "http_status", "route_label", "transition_failure_kind",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.ops.request_timeline", description=__doc__.splitlines()[0])
    parser.add_argument("--id", required=True, help="a request_id, job_id, run_id, trace_id or message_id")
    parser.add_argument("--extra", action="append", default=[], help="another log file (e.g. Modal logs)")
    parser.add_argument("--json", action="store_true", help="print the matched lines as JSON")
    args = parser.parse_args(argv)
    lines = list(parse_lines(sys.stdin))
    for path in args.extra:
        with open(path, encoding="utf-8") as handle:
            lines.extend(parse_lines(handle, default_service="gpu"))
    found = timeline(lines, args.id)
    if not found:
        print(f"no line carries {args.id}", file=sys.stderr)
        return 1
    for line in found:
        if args.json:
            print(json.dumps({"service": line.service, **line.payload}, sort_keys=True))
            continue
        fields = " ".join(f"{key}={line.payload[key]}" for key in _SHOWN if line.payload.get(key) not in (None, ""))
        print(f"{line.timestamp}  {line.service:<16} {fields}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
