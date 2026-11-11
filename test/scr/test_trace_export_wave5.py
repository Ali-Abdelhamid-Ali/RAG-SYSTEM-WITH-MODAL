"""Trace export runs several jobs at once and never retries a rate limit (plan 2026-11-11 wave 5)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.trace_export import BoundedJobTraceSink
from scr.trace_langsmith import LangSmithSettings, LangSmithTraceExporter


def test_the_drain_processes_up_to_concurrency_jobs_at_once() -> None:
    running = {"now": 0, "most": 0}

    sink = BoundedJobTraceSink(loader=SimpleNamespace(), exporter=SimpleNamespace(), redactor=SimpleNamespace(),
                               capacity=10, max_age_seconds=60, concurrency=4)

    async def slow(job_id, enqueued_at):
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
        await asyncio.sleep(0.01)
        running["now"] -= 1

    sink._process = slow  # type: ignore[method-assign]
    for _ in range(10):
        assert sink.submit_job_completed(uuid4())
    assert asyncio.run(sink.drain_once()) == 10
    assert running["most"] == 4
    with pytest.raises(ValueError):
        BoundedJobTraceSink(loader=None, exporter=None, redactor=None, capacity=1, max_age_seconds=1, concurrency=0)


def test_after_a_rate_limit_exports_pause_and_are_counted_not_sent() -> None:
    created: list[dict] = []
    settings = LangSmithSettings(endpoint="https://eu.api.smith.langchain.com", api_key="k" * 40, no_retry=True,
                                 rate_limit_pause_seconds=600)
    exporter = LangSmithTraceExporter(settings, client_factory=lambda _s: SimpleNamespace(create_run=created.append))
    error = RuntimeError("limit")
    error.response = SimpleNamespace(status_code=429)  # type: ignore[attr-defined]
    exporter.note_send_error(error)
    from scr.trace_redaction import RedactedTrace

    exporter.export_sync(RedactedTrace.__new__(RedactedTrace))
    assert created == [] and exporter.rate_limited == 1


def test_the_retry_settings_default_to_the_earlier_behaviour() -> None:
    from scr.trace_redaction import TraceExportSettings

    settings = LangSmithSettings.from_environment(
        TraceExportSettings(endpoint="https://eu.api.smith.langchain.com", endpoint_class="cloud"),
        {"LANGSMITH_API_KEY": "k" * 40},
    )
    assert settings.no_retry is False and settings.rate_limit_pause_seconds == 3600
