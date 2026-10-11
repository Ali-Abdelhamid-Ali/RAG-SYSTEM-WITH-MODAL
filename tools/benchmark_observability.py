"""Opt-in microbenchmark for the request observability middleware.

This is deliberately an in-process ASGI microbenchmark, not a load test or a
claim about database, Redis, BGE, or MedMo latency.  It compares the same
minimal response fixture with and without ``RequestObservabilityMiddleware``.
Both paths have an enabled logging sink; only the middleware path emits its
normal safe lifecycle records.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import io
import json
import logging
from pathlib import Path
from statistics import median
import sys
import time
from typing import Any, Awaitable, Callable

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scr.main import RequestObservabilityMiddleware
from scr.observability import _HANDLER_MARKER, _JsonMetricFormatter, logger as metric_logger


_ASGIApp = Callable[[dict[str, Any], Callable[[], Awaitable[dict[str, Any]]], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RunMeasurement:
    baseline_p95_us: float
    instrumented_p95_us: float
    relative_p95_percent: float
    order: str


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    fixture: str
    iterations_per_run: int
    warmup_runs: int
    paired_runs: int
    logging_sink: str
    pairs: tuple[RunMeasurement, ...]
    median_baseline_p95_us: float
    median_instrumented_p95_us: float
    median_absolute_overhead_us: float
    median_relative_p95_percent: float
    max_relative_p95_percent: float
    release_gate_evaluable: bool
    release_gate_reason: str


async def _fixture_app(_scope: dict[str, Any], _receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})


async def _fixture_stream_app(_scope: dict[str, Any], _receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    """A small final-body stream fixture with no I/O or application work."""

    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b'{"part":', "more_body": True})
    await send({"type": "http.response.body", "body": b'"one",', "more_body": True})
    await send({"type": "http.response.body", "body": b'"ok":true}', "more_body": False})


async def _receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: dict[str, Any]) -> None:
    return None


def _scope() -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/v1/health/chat/live",
        "raw_path": b"/v1/health/chat/live",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 49152),
        "server": ("benchmark", 80),
    }


def _p95(values_ns: list[int]) -> float:
    ordered = sorted(values_ns)
    index = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * 0.95)))
    return ordered[index] / 1_000


async def _run(app: _ASGIApp, iterations: int) -> float:
    values: list[int] = []
    for _ in range(iterations):
        started = time.perf_counter_ns()
        await app(_scope(), _receive, _send)
        values.append(time.perf_counter_ns() - started)
    return _p95(values)


def _enabled_sink() -> tuple[logging.Handler, io.StringIO, tuple[list[logging.Handler], int, bool]]:
    """Temporarily isolate the metrics logger to one enabled in-memory sink."""

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.INFO)
    # ``log_metric`` configures this namespace lazily.  Marking this ordinary
    # in-memory handler as its one safe handler prevents it adding the normal
    # stderr-backed writer during the measured runs, while keeping formatting
    # and INFO emission enabled.
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(_JsonMetricFormatter())
    previous = (list(metric_logger.handlers), metric_logger.level, metric_logger.propagate)
    for existing in previous[0]:
        metric_logger.removeHandler(existing)
    metric_logger.addHandler(handler)
    metric_logger.setLevel(logging.INFO)
    metric_logger.propagate = False
    return handler, stream, previous


async def measure(
    *,
    iterations: int = 1_000,
    warmup_runs: int = 5,
    paired_runs: int = 5,
    fixture: str = "multi_chunk_stream",
) -> BenchmarkResult:
    """Run paired baseline/current middleware measurements with one sink."""

    if min(iterations, warmup_runs, paired_runs) < 1:
        raise ValueError("iterations, warmup_runs, and paired_runs must be positive")
    fixtures: dict[str, _ASGIApp] = {
        "final_body": _fixture_app,
        "multi_chunk_stream": _fixture_stream_app,
    }
    if fixture not in fixtures:
        raise ValueError("fixture must be final_body or multi_chunk_stream")
    baseline = fixtures[fixture]
    instrumented = RequestObservabilityMiddleware(baseline)
    handler, _stream, previous = _enabled_sink()
    try:
        def clear_sink() -> None:
            _stream.seek(0)
            _stream.truncate(0)

        for _ in range(warmup_runs):
            clear_sink()
            await _run(baseline, iterations)
            clear_sink()
            await _run(instrumented, iterations)
            clear_sink()
        pairs: list[RunMeasurement] = []
        for index in range(paired_runs):
            # Alternate pair order to avoid consistently charging warm-cache
            # effects to one side.  Both sides retain the same enabled sink.
            if index % 2:
                instrumented_p95 = await _run(instrumented, iterations)
                clear_sink()
                baseline_p95 = await _run(baseline, iterations)
                order = "instrumented_then_baseline"
            else:
                baseline_p95 = await _run(baseline, iterations)
                clear_sink()
                instrumented_p95 = await _run(instrumented, iterations)
                order = "baseline_then_instrumented"
            clear_sink()
            relative = ((instrumented_p95 - baseline_p95) / baseline_p95 * 100) if baseline_p95 else 0.0
            pairs.append(RunMeasurement(baseline_p95, instrumented_p95, relative, order))
    finally:
        metric_logger.removeHandler(handler)
        handler.close()
        metric_logger.setLevel(previous[1])
        metric_logger.propagate = previous[2]
        for existing in previous[0]:
            metric_logger.addHandler(existing)
    return BenchmarkResult(
        fixture=f"in_process_asgi_{fixture}_no_network",
        iterations_per_run=iterations,
        warmup_runs=warmup_runs,
        paired_runs=paired_runs,
        logging_sink="enabled_in_memory_logging.Handler",
        pairs=tuple(pairs),
        median_baseline_p95_us=median(pair.baseline_p95_us for pair in pairs),
        median_instrumented_p95_us=median(pair.instrumented_p95_us for pair in pairs),
        median_absolute_overhead_us=median(pair.instrumented_p95_us - pair.baseline_p95_us for pair in pairs),
        median_relative_p95_percent=median(pair.relative_p95_percent for pair in pairs),
        max_relative_p95_percent=max(pair.relative_p95_percent for pair in pairs),
        release_gate_evaluable=False,
        release_gate_reason=(
            "A synthetic no-I/O ASGI fixture has no representative pre-change request baseline; "
            "this records middleware microcost only."
        ),
    )


def _serialize(result: BenchmarkResult) -> dict[str, Any]:
    return {**asdict(result), "pairs": [asdict(pair) for pair in result.pairs]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Paired ASGI observability microbenchmark")
    parser.add_argument("--iterations", type=int, default=1_000)
    parser.add_argument("--warmup-runs", type=int, default=5)
    parser.add_argument("--paired-runs", type=int, default=5)
    parser.add_argument("--fixture", choices=("final_body", "multi_chunk_stream"), default="multi_chunk_stream")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(measure(
        iterations=args.iterations,
        warmup_runs=args.warmup_runs,
        paired_runs=args.paired_runs,
        fixture=args.fixture,
    ))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(_serialize(result), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(_serialize(result), ensure_ascii=False))


if __name__ == "__main__":
    main()
