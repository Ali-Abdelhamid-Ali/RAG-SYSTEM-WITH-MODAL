"""Mirror of ``scr/integrations/model_telemetry.py``.

Since M8.2 (2026-10-12) a model call is captured in process and handed to the
M8.1 trace seam; ``model_runs`` was dropped.  These tests prove what a run
carries into the trace, that capture never blocks or fails a call, and that
nothing is written to a database.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import inspect
from uuid import UUID, uuid4

import pytest

import scr.integrations.model_telemetry as model_telemetry
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.integrations.model_telemetry import (
    InputAttachmentSnapshot,
    ModelInvocation,
    ModelInvocationFinish,
    NullModelRunRecorder,
    PromptMessageSnapshot,
    ProviderUsage,
    RequestParametersSnapshot,
    TraceModelRunRecorder,
    model_run_fact,
)
from scr.stores.access.backend_client import StudentAccessContext
from scr.trace_export import BoundedJobTraceSink, JobTraceRecord, ModelRunFact, NULL_JOB_TRACE_SINK


def _native_invocation(**changes) -> ModelInvocation:
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = RavenMessageRef(
        owner_user_id=owner.user_id,
        site="synthetic.test",
        channel_id=f"thread-{uuid4().hex}",
        message_id=f"question-{uuid4().hex}",
    )
    invocation = ModelInvocation(
        run_id=uuid4(),
        chat_id=None,
        kind="answer",
        configured_model="synthetic-model",
        provider="gateway",
        owner=owner,
        logical_request_id=str(uuid4()),
        prompt_version="raven-native-answer-v1",
        native_ref=reference,
        native_source_revision=1,
        prompt_messages=(
            PromptMessageSnapshot(role="system", content="synthetic system"),
            PromptMessageSnapshot(role="user", content="synthetic question"),
        ),
        request_parameters=RequestParametersSnapshot(model="synthetic-model", max_tokens=16, temperature=0.2),
    )
    return replace(invocation, **changes)


class _Sink:
    def __init__(self) -> None:
        self.calls: list[tuple[object, object]] = []

    def record_model_run(self, job_id, fact) -> None:
        self.calls.append((job_id, fact))


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self.now
        self.now += timedelta(milliseconds=250)
        return value


def test_a_native_invocation_has_no_legacy_message_uuid_slot() -> None:
    """``triggering_message_id`` only fed the dropped ``model_runs`` column."""

    with pytest.raises(TypeError):
        replace(_native_invocation(), triggering_message_id=uuid4())
    with pytest.raises(TypeError):
        replace(_native_invocation(), answer_message_id=uuid4())
    with pytest.raises(ValueError, match="exactly one"):
        replace(_native_invocation(), chat_id=uuid4())


def test_a_finished_call_is_filed_under_its_job_with_every_traced_field() -> None:
    sink, clock = _Sink(), _Clock()
    recorder = TraceModelRunRecorder(sink, clock=clock)
    invocation = _native_invocation(
        input_attachment=InputAttachmentSnapshot(content_type="image/png", name="verified-native-image", byte_count=7),
    )
    assert asyncio.run(recorder.start(invocation)) is True
    finished = ModelInvocationFinish(
        outcome="succeeded", latency_ms=240, upstream_http_status=200, gateway_request_id="gateway-1",
        returned_model="synthetic-model-returned", finish_reason="stop",
        usage=ProviderUsage(input_tokens=11, output_tokens=7, total_tokens=18, cached_tokens=2, usage_source="upstream_reported"),
    )
    assert asyncio.run(recorder.finish(invocation, finished)) is True
    assert len(sink.calls) == 1
    job_id, fact = sink.calls[0]
    assert job_id == invocation.logical_request_id
    assert fact == ModelRunFact(
        run_id=invocation.run_id,
        invocation_kind="answer",
        outcome="succeeded",
        provider="gateway",
        configured_model="synthetic-model",
        returned_model="synthetic-model-returned",
        prompt_version="raven-native-answer-v1",
        started_at=datetime(2026, 10, 12, 9, 0, tzinfo=UTC),
        completed_at=datetime(2026, 10, 12, 9, 0, 0, 250_000, tzinfo=UTC),
        latency_ms=240,
        input_tokens=11,
        output_tokens=7,
        total_tokens=18,
        cached_tokens=2,
        finish_reason="stop",
        failure_kind=None,
        upstream_http_status=200,
        usage_source="upstream_reported",
        max_tokens=16,
        temperature=0.2,
        has_image=True,
        prompt_messages=(
            {"role": "system", "content": "synthetic system"},
            {"role": "user", "content": "synthetic question"},
        ),
    )


def test_unknown_usage_stays_null_and_a_failure_keeps_its_kind() -> None:
    fact = model_run_fact(
        _native_invocation(request_parameters=None, prompt_messages=None),
        ModelInvocationFinish(outcome="failed", latency_ms=5, failure_kind="gateway_http_rejection", upstream_http_status=503),
        started_at=None,
        completed_at=None,
    )
    assert (fact.input_tokens, fact.output_tokens, fact.total_tokens, fact.cached_tokens, fact.usage_source) == (None,) * 5
    assert (fact.outcome, fact.failure_kind) == ("failed", "gateway_http_rejection")
    assert (fact.max_tokens, fact.temperature, fact.prompt_messages, fact.has_image) == (None, None, None, False)


def test_capture_never_blocks_a_call_and_never_raises() -> None:
    """A sink that fails, or no sink at all, must leave the model call untouched."""

    class _Exploding:
        def record_model_run(self, job_id, fact) -> None:
            raise RuntimeError("sink down")

    invocation = _native_invocation()
    finish = ModelInvocationFinish(outcome="succeeded", latency_ms=1)
    exploding = TraceModelRunRecorder(_Exploding())
    assert asyncio.run(exploding.start(invocation)) is True
    assert asyncio.run(exploding.finish(invocation, finish)) is False
    for recorder in (TraceModelRunRecorder(), TraceModelRunRecorder(NULL_JOB_TRACE_SINK), NullModelRunRecorder()):
        assert asyncio.run(recorder.start(invocation)) is True
        assert asyncio.run(recorder.finish(invocation, finish)) is True
    assert repr(TraceModelRunRecorder()) == "TraceModelRunRecorder(enabled=False)"


def test_the_null_sink_disables_the_recorder_so_nothing_is_kept_or_built(monkeypatch) -> None:
    """Tracing disabled (the default) keeps nothing: no start time, no fact."""

    import scr.integrations.model_telemetry as telemetry

    recorder = TraceModelRunRecorder(NULL_JOB_TRACE_SINK)
    assert repr(recorder) == "TraceModelRunRecorder(enabled=False)"
    monkeypatch.setattr(telemetry, "model_run_fact", lambda *_a, **_k: pytest.fail("a fact was built"))
    invocation = _native_invocation()
    assert asyncio.run(recorder.start(invocation)) is True
    assert recorder._started == {}
    assert asyncio.run(recorder.finish(invocation, ModelInvocationFinish(outcome="succeeded", latency_ms=1))) is True


def test_a_run_reaches_the_job_trace_through_the_bounded_sink() -> None:
    """End to end in process: recorder -> sink fact buffer -> the record the exporter builds."""

    class _Loader:
        def load_job_trace(self, job_id):  # pragma: no cover - not reached in this test
            raise AssertionError

    from scr.trace_redaction import TraceRedactor

    sink = BoundedJobTraceSink(
        loader=_Loader(), exporter=object(), redactor=object.__new__(TraceRedactor),  # type: ignore[arg-type]
        capacity=4, max_age_seconds=60,
    )
    job_id = uuid4()
    invocation = _native_invocation(logical_request_id=str(job_id))
    recorder = TraceModelRunRecorder(sink)
    asyncio.run(recorder.start(invocation))
    asyncio.run(recorder.finish(invocation, ModelInvocationFinish(outcome="succeeded", latency_ms=3)))
    facts = sink.facts.take(job_id)
    assert facts is not None
    record = facts.apply(JobTraceRecord(
        job_id=job_id, kind="answer", state="delivered", owner_user_id="o", site="s", channel_id="c",
        question_message_id="q",
    ))
    assert [run.run_id for run in record.model_runs] == [invocation.run_id]
    assert isinstance(record.model_runs[0].run_id, UUID)


def test_the_module_writes_to_no_database() -> None:
    source = inspect.getsource(model_telemetry)
    for forbidden in ("sqlalchemy", "session_factory", "ModelRunRepository", "scr.DB.crud", "scr.DB.models"):
        assert forbidden not in source
    assert not hasattr(model_telemetry, "SQLAlchemyModelRunRecorder")


def test_the_study_answer_min_tokens_is_recorded_with_the_run() -> None:
    """Plan 2026-11-08 A1: the floor actually sent is part of the run fact."""

    from scr.integrations.raven_chat_service import _with_actual_request_snapshot

    invocation = _native_invocation(request_parameters=None)
    payload = {"model": "synthetic-model", "max_tokens": 2048, "messages": [{"role": "user", "content": "q"}]}
    plain = _with_actual_request_snapshot(invocation, dict(payload))
    floored = _with_actual_request_snapshot(invocation, {**payload, "min_tokens": 48})
    assert plain.request_parameters.min_tokens is None
    assert floored.request_parameters.min_tokens == 48
    finish = ModelInvocationFinish(outcome="succeeded", latency_ms=1, usage=ProviderUsage(), finish_reason="stop")
    assert model_run_fact(floored, finish, started_at=None, completed_at=None).min_tokens == 48
