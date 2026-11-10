"""The log tools rebuild one request's path and a window's report."""
from __future__ import annotations

import io
import json

from tools.ops import log_report, request_timeline
from tools.ops.log_lines import parse_lines, percentile, report, timeline


def _line(service: str, **payload) -> str:
    return f"{service}-1  | {json.dumps(payload)}"


LINES = [
    _line("api", event="stage_end", stage="http_request", request_id="r1", timestamp_utc="2026-11-10T10:00:00.000Z", duration_ms=40, outcome="success"),
    _line("api", event="job_transition", transition="accept_native_answer", request_id="r1", job_id="j1", timestamp_utc="2026-11-10T10:00:00.010Z"),
    _line("dispatcher", event="stage_end", stage="turn_analysis", job_id="j1", run_id="u1", timestamp_utc="2026-11-10T10:00:01.000Z", duration_ms=900, outcome="success"),
    _line("gateway", event="stage_end", stage="upstream_response", run_id="u1", timestamp_utc="2026-11-10T10:00:01.500Z", duration_ms=500, outcome="failure", error_code="upstream_503"),
    _line("api", event="stage_end", stage="http_request", request_id="other", timestamp_utc="2026-11-10T10:00:02.000Z", duration_ms=10, outcome="success"),
    "not json at all",
]


def test_timeline_follows_one_id_to_the_job_and_its_runs() -> None:
    found = timeline(parse_lines(LINES), "r1")
    assert [line.service for line in found] == ["api", "api", "dispatcher", "gateway"]
    assert all(line.payload.get("request_id") != "other" for line in found)


def test_report_counts_errors_and_percentiles_per_step() -> None:
    result = report(parse_lines(LINES))
    assert result.lines == 5
    assert result.errors[("gateway:upstream_response", "upstream_503")] == 1
    stages = {stage: (n, p50, p95) for stage, n, p50, p95 in result.stage_table()}
    assert stages["api:http_request"] == (2, 10, 40)
    assert percentile([1, 2, 3, 4, 100], 0.95) == 100


def test_clis_read_stdin(monkeypatch, capsys) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(LINES)))
    assert request_timeline.main(["--id", "j1"]) == 0
    assert "turn_analysis" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(LINES)))
    assert log_report.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "upstream_503"
