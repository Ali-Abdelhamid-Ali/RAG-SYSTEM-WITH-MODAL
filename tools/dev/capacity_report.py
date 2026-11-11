"""One capacity report from Modal's own logs and ours (plan 2026-11-11, wave 0.1).

Every capacity number comes from data, never an estimate:

* Modal ``gpu_request`` lines (one per GPU HTTP request and per model-lane
  batch, ``--show-container-id``): concurrent requests inside each container
  per second (what Modal's dashboard calls concurrency), per-route latency,
  lane batch size, queue wait and busy fraction (sum of batch time / wall);
* SGLang ``Decode batch`` / ``Prefill batch`` lines: running requests, KV
  token usage, queue, generation throughput, prefix-cache hits;
* ``coldstart_phase`` marks: each container's start-up timeline;
* our ``stage_end`` JSON lines (``dc logs`` or the hourly archive): p50/p95
  per stage and the calls per question.

Fetch from Modal (needs the CLI login) or read saved files:

    .venv/bin/python tools/dev/capacity_report.py --since 2026-11-11T12:35:00Z --until 2026-11-11T12:54:00Z
    .venv/bin/python tools/dev/capacity_report.py --gpu-log gpu.log --sglang-log sglang.log --ours ours.log

The parsers are pure functions; only ``fetch_modal_lines`` touches the network.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "GpuRecord", "coldstart_timeline", "concurrency_report", "lane_report", "our_stage_report",
    "parse_gpu_lines", "percentile", "route_report", "sglang_report",
]

APP_NAME = "rag-query-path-inference"
_QUIET_ROUTES = frozenset({"readyz", "healthz", "health"})
_DECODE = re.compile(
    r"\[(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] Decode batch, #running-req: (?P<running>\d+), #token: (?P<tokens>\d+), "
    r"token usage: (?P<usage>[\d.]+).*?gen throughput \(token/s\): (?P<throughput>[\d.]+), #queue-req: (?P<queue>\d+)")
_PREFILL = re.compile(r"\[(?P<ts>[^\]]+)\] Prefill batch, #new-seq: (?P<seqs>\d+), #new-token: (?P<new>\d+), "
                      r"#cached-token: (?P<cached>\d+)")
_COLDSTART = re.compile(r'"coldstart_phase": "(?P<phase>[a-z_]+)", "unix": (?P<unix>[\d.]+)')


def percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


@dataclass(frozen=True, slots=True)
class GpuRecord:
    container: str
    route: str
    end: float
    duration_ms: float
    batch_size: int | None = None
    queue_wait_ms: float | None = None

    @property
    def start(self) -> float:
        return self.end - self.duration_ms / 1000

    @property
    def is_lane(self) -> bool:
        return self.route.endswith("_lane")


def _split_container(line: str) -> tuple[str, str]:
    head, _, rest = line.partition(" ")
    return (head, rest) if head.startswith("ta-") else ("unknown", line)


def parse_gpu_lines(lines: Iterable[str]) -> list[GpuRecord]:
    """``gpu_request`` JSON lines, each optionally prefixed by its container id."""

    records = []
    for line in lines:
        container, rest = _split_container(line.strip())
        start = rest.find("{")
        if start < 0:
            continue
        try:
            row = json.loads(rest[start:])
        except ValueError:
            continue
        if row.get("event") != "gpu_request" or "timestamp_utc" not in row:
            continue
        end = datetime.fromisoformat(str(row["timestamp_utc"]).replace("Z", "+00:00")).timestamp()
        records.append(GpuRecord(
            container=container, route=str(row.get("route_label") or "unknown"), end=end,
            duration_ms=float(row.get("duration_ms") or 0), batch_size=row.get("batch_size"),
            queue_wait_ms=row.get("queue_wait_ms"),
        ))
    return records


def concurrency_report(records: Sequence[GpuRecord]) -> dict[str, Any]:
    """Concurrent HTTP requests inside each container, sampled every second (Modal's 'concurrency')."""

    report: dict[str, Any] = {}
    by_container: dict[str, list[GpuRecord]] = defaultdict(list)
    for record in records:
        if not record.is_lane and record.route not in _QUIET_ROUTES:
            by_container[record.container].append(record)
    for container, items in by_container.items():
        first, last = int(min(r.start for r in items)), int(max(r.end for r in items)) + 1
        per_second, by_route = [], defaultdict(list)
        routes = {r.route for r in items}
        for second in range(first, last):
            point = second + 0.5
            active = [r.route for r in items if r.start <= point < r.end]
            per_second.append(len(active))
            for route in routes:
                by_route[route].append(active.count(route))
        busy = [value for value in per_second if value]
        report[container] = {
            "requests": len(items), "seconds": last - first,
            "concurrent_avg_busy": round(sum(busy) / len(busy), 1) if busy else 0,
            "concurrent_p95": percentile(busy, 0.95), "concurrent_max": max(per_second) if per_second else 0,
            "avg_by_route": {route: round(sum(v) / len(busy), 1) for route, v in by_route.items()} if busy else {},
        }
    return report


def route_report(records: Sequence[GpuRecord]) -> dict[str, Any]:
    durations: dict[str, list[float]] = defaultdict(list)
    for record in records:
        if not record.is_lane:
            durations[record.route].append(record.duration_ms)
    return {route: {"n": len(v), "p50_ms": percentile(v, 0.5), "p95_ms": percentile(v, 0.95), "max_ms": max(v)}
            for route, v in durations.items()}


def lane_report(records: Sequence[GpuRecord]) -> dict[str, Any]:
    """Model-lane batching: batch size, queue wait and busy fraction (sum of batch time / wall)."""

    lanes: dict[tuple[str, str], list[GpuRecord]] = defaultdict(list)
    for record in records:
        if record.is_lane:
            lanes[(record.container, record.route)].append(record)
    report: dict[str, Any] = {}
    for (container, route), items in lanes.items():
        wall = max(r.end for r in items) - min(r.start for r in items)
        sizes = [r.batch_size or 0 for r in items]
        waits = [float(r.queue_wait_ms or 0) for r in items]
        report[f"{container}:{route}"] = {
            "batches": len(items), "avg_batch": round(sum(sizes) / len(sizes), 2), "max_batch": max(sizes),
            "queue_wait_p50_ms": percentile(waits, 0.5), "queue_wait_p95_ms": percentile(waits, 0.95),
            "busy_fraction": round(sum(r.duration_ms for r in items) / 1000 / wall, 3) if wall > 0 else None,
        }
    return report


def sglang_report(lines: Iterable[str]) -> dict[str, Any]:
    running, usage, throughput, queue, prefill_new, prefill_cached = [], [], [], [], 0, 0
    for line in lines:
        match = _DECODE.search(line)
        if match:
            running.append(int(match["running"]))
            usage.append(float(match["usage"]))
            throughput.append(float(match["throughput"]))
            queue.append(int(match["queue"]))
            continue
        match = _PREFILL.search(line)
        if match:
            prefill_new += int(match["new"])
            prefill_cached += int(match["cached"])
    if not running:
        return {"decode_lines": 0}
    return {
        "decode_lines": len(running),
        "running_avg": round(sum(running) / len(running), 1), "running_max": max(running),
        "kv_usage_avg": round(sum(usage) / len(usage), 3), "kv_usage_max": max(usage),
        "gen_tokens_per_s_avg": round(sum(throughput) / len(throughput)), "queue_max": max(queue),
        "prefix_cache_hit_rate": round(prefill_cached / (prefill_new + prefill_cached), 3)
        if prefill_new + prefill_cached else None,
    }


def coldstart_timeline(lines: Iterable[str]) -> dict[str, dict[str, float]]:
    """Seconds from ``http_server_imported`` to each later phase, per container."""

    phases: dict[str, dict[str, float]] = defaultdict(dict)
    for line in lines:
        container, rest = _split_container(line.strip())
        match = _COLDSTART.search(rest)
        if match:
            phases[container].setdefault(match["phase"], float(match["unix"]))
    timeline = {}
    for container, marks in phases.items():
        origin = marks.get("http_server_imported", min(marks.values()))
        timeline[container] = {phase: round(at - origin, 1) for phase, at in sorted(marks.items(), key=lambda kv: kv[1])}
    return timeline


def our_stage_report(lines: Iterable[str]) -> dict[str, Any]:
    """Our ``stage_end`` lines: p50/p95 per (service, stage) and GPU calls per answered job."""

    durations: dict[str, list[float]] = defaultdict(list)
    per_job: dict[str, Counter] = defaultdict(Counter)
    failures: Counter = Counter()
    for line in lines:
        start = line.find("{")
        if start < 0:
            continue
        try:
            row = json.loads(line[start:])
        except ValueError:
            continue
        if row.get("event") == "stage_end" and isinstance(row.get("duration_ms"), (int, float)):
            durations[f"{row.get('service', '?')}:{row.get('stage')}"].append(row["duration_ms"])
            job = row.get("job_id")
            if job and row.get("stage") in {"generation", "query_embedding", "rerank", "turn_analysis",
                                            "attachment_reference"}:
                per_job[job][row["stage"]] += 1
        if row.get("event") == "job_transition" and row.get("transition_failure_kind"):
            failures[row["transition_failure_kind"]] += 1
    calls = [sum(c.values()) for c in per_job.values()]
    repeated_analysis = sum(1 for c in per_job.values() if c["turn_analysis"] > 1)
    return {
        "stages": {k: {"n": len(v), "p50_ms": percentile(v, 0.5), "p95_ms": percentile(v, 0.95)}
                   for k, v in sorted(durations.items(), key=lambda kv: -len(kv[1]))[:40]},
        "jobs": len(per_job), "model_calls_per_job_avg": round(sum(calls) / len(calls), 2) if calls else None,
        "jobs_with_repeated_turn_analysis": repeated_analysis,
        "failure_kinds": dict(failures.most_common(15)),
    }


def fetch_modal_lines(*, since: str, until: str, search: str, profile: str | None, app: str = APP_NAME) -> list[str]:
    """``modal app logs`` for a window (read-only)."""

    env = dict(os.environ)
    if profile:
        env["MODAL_PROFILE"] = profile
    modal = str(Path(sys.executable).with_name("modal"))
    command = [modal, "app", "logs", app, "--since", since, "--until", until, "--search", search, "--show-container-id"]
    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=900)
    return done.stdout.splitlines()


def build_report(*, gpu_lines: Sequence[str], sglang_lines: Sequence[str], coldstart_lines: Sequence[str],
                 our_lines: Sequence[str]) -> dict[str, Any]:
    records = parse_gpu_lines(gpu_lines)
    return {
        "gpu_requests": len(records),
        "routes": route_report(records),
        "containers": concurrency_report(records),
        "lanes": lane_report(records),
        "sglang": sglang_report(sglang_lines),
        "coldstart": coldstart_timeline(coldstart_lines),
        "ours": our_stage_report(our_lines) if our_lines else None,
    }


def _read(path: Path | None) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="capacity_report.py", description=__doc__.splitlines()[0])
    parser.add_argument("--since", help="ISO time; with --until, fetch from Modal")
    parser.add_argument("--until")
    parser.add_argument("--profile", default=os.environ.get("MODAL_PROFILE", "bdccoworking"))
    parser.add_argument("--gpu-log", type=Path)
    parser.add_argument("--sglang-log", type=Path)
    parser.add_argument("--coldstart-log", type=Path)
    parser.add_argument("--ours", type=Path, help="our dc logs / archive (plain text)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.since and args.until:
        gpu = fetch_modal_lines(since=args.since, until=args.until, search="gpu_request", profile=args.profile)
        sglang = fetch_modal_lines(since=args.since, until=args.until, search="batch, #", profile=args.profile)
        coldstart = fetch_modal_lines(since=args.since, until=args.until, search="coldstart_phase", profile=args.profile)
    else:
        gpu, sglang, coldstart = _read(args.gpu_log), _read(args.sglang_log), _read(args.coldstart_log)
    report = build_report(gpu_lines=gpu, sglang_lines=sglang, coldstart_lines=coldstart, our_lines=_read(args.ours))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
