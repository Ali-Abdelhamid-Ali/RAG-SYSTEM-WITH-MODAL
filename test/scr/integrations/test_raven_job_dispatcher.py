"""Supervisor entrypoint contract for the active native dispatcher."""
from __future__ import annotations

import asyncio
import runpy


def test_module_entrypoint_runs_the_canonical_dispatcher_once(monkeypatch) -> None:
    """The process wrapper must not grow a second dispatcher implementation."""
    import scr.integrations.raven_job_service as job_service

    # WS4: ``rest`` is the default; this pins the bridge mode, which adds no keyword.
    monkeypatch.setenv("RAVEN_INTEGRATION_MODE", "legacy_bridge")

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
    namespace = runpy.run_module("scr.integrations.raven_job_dispatcher", run_name="__main__")

    assert called == ["canonical-dispatcher"]
    # M8.1: the composition root hands the dispatcher both trace ports.
    from scr.integrations.raven_job_trace_loader import SqlAlchemyJobTraceLoader
    from scr.trace_langsmith import langsmith_trace_exporter_factory

    from functools import partial
    from scr.integrations.student_feedback_delivery import running_student_feedback_delivery
    maintenance = ports[0]["feedback_maintenance"]
    assert isinstance(maintenance, partial)
    assert maintenance.func is running_student_feedback_delivery
    assert maintenance.args == ()
    from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection
    assert maintenance.keywords["owner_reader"] is namespace["read_feedback_trace_owner"]
    assert isinstance(maintenance.keywords["job_projection"], SQLFeedbackJobProjection)
    assert set(maintenance.keywords) == {"owner_reader", "job_projection"}
    assert ports == [{
        "trace_loader_factory": SqlAlchemyJobTraceLoader,
        "trace_exporter_factory": langsmith_trace_exporter_factory,
        "feedback_maintenance": maintenance,
    }]
