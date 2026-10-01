"""Supervisor entrypoint contract for the active native dispatcher."""
from __future__ import annotations

import asyncio
import runpy


def test_module_entrypoint_runs_the_canonical_dispatcher_once(monkeypatch) -> None:
    """The process wrapper must not grow a second dispatcher implementation."""
    import scr.integrations.raven_job_service as job_service

    called: list[str] = []

    async def dispatcher() -> None:
        called.append("canonical-dispatcher")

    actual_run = asyncio.run
    monkeypatch.setattr(job_service, "run_dispatcher_from_environment", dispatcher)

    def run_coroutine(coroutine) -> None:
        actual_run(coroutine)

    monkeypatch.setattr(asyncio, "run", run_coroutine)
    runpy.run_module("scr.integrations.raven_job_dispatcher", run_name="__main__")

    assert called == ["canonical-dispatcher"]
