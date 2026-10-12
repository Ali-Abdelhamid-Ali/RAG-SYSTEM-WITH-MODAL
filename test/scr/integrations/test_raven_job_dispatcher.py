"""Supervisor entrypoint contract for the active native dispatcher."""
from __future__ import annotations

import asyncio
import runpy


def test_module_entrypoint_runs_the_canonical_dispatcher_once(monkeypatch) -> None:
    """The process wrapper must not grow a second dispatcher implementation."""
    import scr.integrations.raven_job_service as job_service

    called: list[str] = []
    ports: list[dict] = []

    async def dispatcher(**kwargs) -> None:
        called.append("canonical-dispatcher")
        ports.append(kwargs)

    actual_run = asyncio.run
    monkeypatch.setattr(job_service, "run_dispatcher_from_environment", dispatcher)

    def run_coroutine(coroutine) -> None:
        actual_run(coroutine)

    monkeypatch.setattr(asyncio, "run", run_coroutine)
    runpy.run_module("scr.integrations.raven_job_dispatcher", run_name="__main__")

    assert called == ["canonical-dispatcher"]
    # M8.1: the composition root hands the dispatcher both trace ports.
    from scr.integrations.raven_job_trace_loader import SqlAlchemyJobTraceLoader
    from scr.trace_langsmith import langsmith_trace_exporter_factory

    assert ports == [{
        "trace_loader_factory": SqlAlchemyJobTraceLoader,
        "trace_exporter_factory": langsmith_trace_exporter_factory,
    }]
