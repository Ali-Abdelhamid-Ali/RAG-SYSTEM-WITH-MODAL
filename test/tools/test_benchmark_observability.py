from __future__ import annotations

import asyncio

from tools.benchmark_observability import measure


def test_observability_microbenchmark_returns_paired_enabled_sink_measurements() -> None:
    result = asyncio.run(measure(iterations=3, warmup_runs=1, paired_runs=2))

    assert result.fixture == "in_process_asgi_multi_chunk_stream_no_network"
    assert result.logging_sink == "enabled_in_memory_logging.Handler"
    assert len(result.pairs) == 2
    assert all(pair.baseline_p95_us > 0 and pair.instrumented_p95_us > 0 for pair in result.pairs)
    assert {pair.order for pair in result.pairs} == {
        "baseline_then_instrumented",
        "instrumented_then_baseline",
    }
    assert result.median_absolute_overhead_us >= 0
    assert result.release_gate_evaluable is False
    assert "synthetic" in result.release_gate_reason
