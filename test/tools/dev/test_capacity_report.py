"""The capacity report reads Modal's own lines exactly (plan 2026-11-11, wave 0.1)."""
from __future__ import annotations

import json

from tools.dev.capacity_report import (
    build_report, coldstart_timeline, concurrency_report, lane_report, our_stage_report, parse_gpu_lines,
    sglang_report,
)


def _gpu(container: str, route: str, end: str, duration_ms: int, **extra) -> str:
    row = {"event": "gpu_request", "route_label": route, "timestamp_utc": end, "duration_ms": duration_ms, **extra}
    return f"{container} {json.dumps(row)}"


def test_concurrency_counts_overlapping_requests_per_container() -> None:
    lines = [
        _gpu("ta-A", "chat", "2026-11-11T12:00:10.000Z", 10_000),     # 00..10
        _gpu("ta-A", "rerank", "2026-11-11T12:00:06.000Z", 2_000),    # 04..06
        _gpu("ta-A", "readyz", "2026-11-11T12:00:05.000Z", 1),        # ignored
        _gpu("ta-B", "chat", "2026-11-11T12:00:03.000Z", 3_000),
    ]
    report = concurrency_report(parse_gpu_lines(lines))
    assert report["ta-A"]["concurrent_max"] == 2 and report["ta-A"]["requests"] == 2
    assert report["ta-B"]["concurrent_max"] == 1


def test_lane_busy_fraction_batch_and_wait() -> None:
    lines = [
        _gpu("ta-A", "rerank_lane", "2026-11-11T12:00:01.000Z", 500, batch_size=2, queue_wait_ms=10),
        _gpu("ta-A", "rerank_lane", "2026-11-11T12:00:02.000Z", 500, batch_size=4, queue_wait_ms=90),
    ]
    lane = lane_report(parse_gpu_lines(lines))["ta-A:rerank_lane"]
    assert lane["avg_batch"] == 3.0 and lane["max_batch"] == 4
    assert lane["busy_fraction"] == round(1.0 / 1.5, 3)     # 1 s of work over 0.5..2.0


def test_sglang_decode_and_prefix_cache() -> None:
    lines = [
        "[2026-11-11 12:33:01] Decode batch, #running-req: 4, #token: 1667, token usage: 0.05, cuda graph: True, "
        "gen throughput (token/s): 250.5, #queue-req: 0",
        "[2026-11-11 12:33:02] Decode batch, #running-req: 8, #token: 1707, token usage: 0.10, cuda graph: True, "
        "gen throughput (token/s): 400.0, #queue-req: 2",
        "[2026-11-11 12:33:05] Prefill batch, #new-seq: 1, #new-token: 300, #cached-token: 100, token usage: 0.04",
    ]
    report = sglang_report(lines)
    assert report["running_max"] == 8 and report["kv_usage_max"] == 0.10 and report["queue_max"] == 2
    assert report["prefix_cache_hit_rate"] == 0.25


def test_coldstart_timeline_is_relative_to_the_import() -> None:
    lines = [
        'ta-A {"coldstart_phase": "http_server_imported", "unix": 100.0}',
        'ta-A {"coldstart_phase": "sglang_healthy", "unix": 220.5}',
        'ta-A {"coldstart_phase": "query_providers_ready", "unix": 245.0}',
    ]
    assert coldstart_timeline(lines)["ta-A"] == {"http_server_imported": 0.0, "sglang_healthy": 120.5,
                                                  "query_providers_ready": 145.0}


def test_our_stages_and_calls_per_job() -> None:
    def stage(job: str, name: str, ms: int) -> str:
        return "dispatcher-1  | " + json.dumps({"event": "stage_end", "service": "rag-chat-dispatcher",
                                                "stage": name, "duration_ms": ms, "job_id": job})
    lines = [stage("j1", "turn_analysis", 800), stage("j1", "turn_analysis", 900), stage("j1", "generation", 3000),
             stage("j2", "query_embedding", 200), "not json"]
    report = our_stage_report(lines)
    assert report["jobs"] == 2 and report["jobs_with_repeated_turn_analysis"] == 1
    assert report["model_calls_per_job_avg"] == 2.0
    assert report["stages"]["rag-chat-dispatcher:turn_analysis"]["n"] == 2


def test_build_report_without_our_logs() -> None:
    report = build_report(gpu_lines=[], sglang_lines=[], coldstart_lines=[], our_lines=[])
    assert report["gpu_requests"] == 0 and report["ours"] is None and report["sglang"] == {"decode_lines": 0}
