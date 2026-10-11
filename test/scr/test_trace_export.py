"""Mirror test for ``scr/trace_export.py`` -- the exporter seam behind the boundary."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import inspect
from pathlib import Path
import time
from uuid import UUID, uuid4

import pytest

import scr.trace_export as export
from scr.trace_export import (
    NULL_JOB_TRACE_SINK,
    BoundedJobTraceSink,
    EvidenceFact,
    FeedbackFact,
    JobTraceRecord,
    ModelRunFact,
    NullJobTraceSink,
    NullTraceExporter,
    TraceExporter,
    build_job_trace,
    job_trace_sink_from_environment,
    running_job_trace_sink,
)
from scr.trace_redaction import FULL, IDENTIFIERS_ONLY, RedactedTrace, TraceConfigurationRefused, TraceRedactor
from test.scr.test_trace_redaction import (
    ANSWER,
    ARABIC,
    CHANNEL,
    FILE_NAME,
    MESSAGE_ID,
    QUESTION,
    SITE,
    STUDENT,
    assert_no_student_bytes,
)

KEY = b"k" * 32
T0 = datetime(2026, 10, 6, 9, 0, tzinfo=UTC)
TRACEPARENT = "00-fedcba9876543210fedcba9876543210-0123456789abcdef-01"


def record(job_id: UUID | None = None, **overrides: object) -> JobTraceRecord:
    job_id = job_id or uuid4()
    run_id, rewrite_id = uuid4(), uuid4()
    resource_id, version_id = uuid4(), uuid4()
    values: dict[str, object] = dict(
        job_id=job_id, kind="answer", state="delivered", owner_user_id=STUDENT, site=SITE, channel_id=CHANNEL,
        question_message_id=MESSAGE_ID, source_revision=1, traceparent=TRACEPARENT,
        accepted_at=T0, first_pre_dispatch_at=T0 + timedelta(milliseconds=40),
        generation_started_at=T0 + timedelta(milliseconds=60), completed_at=T0 + timedelta(seconds=4),
        attempts=2, failure_kind=None, answer_outcome="model", citation_status="valid",
        valid_citation_count=2, unknown_citation_count=0, source_count=3, cited_sentence_count=2,
        answer_sentence_count=3, question_text=f"{QUESTION} {ARABIC}", answer_text=ANSWER,
        model_runs=(
            ModelRunFact(
                run_id=rewrite_id, invocation_kind="query_rewrite", outcome="succeeded", provider="gateway",
                configured_model="rag-query-medmo", prompt_version="raven-library-query-rewrite-v1",
                started_at=T0 + timedelta(milliseconds=70), completed_at=T0 + timedelta(milliseconds=400),
                latency_ms=330, input_tokens=120, output_tokens=20, total_tokens=140, usage_source="upstream_reported",
                prompt_messages=({"role": "user", "content": QUESTION},),
            ),
            ModelRunFact(
                run_id=run_id, invocation_kind="answer", outcome="succeeded", provider="gateway",
                configured_model="rag-query-medmo", returned_model="rag-query-medmo",
                prompt_version="raven-native-library-answer-v4", started_at=T0 + timedelta(seconds=1),
                completed_at=T0 + timedelta(seconds=3), latency_ms=2000, input_tokens=3100, output_tokens=240,
                total_tokens=3340, cached_tokens=0, finish_reason="stop", upstream_http_status=200,
                usage_source="upstream_reported",
                prompt_messages=({"role": "system", "content": FILE_NAME}, {"role": "user", "content": ARABIC}),
            ),
        ),
        evidence=(
            EvidenceFact(model_run_id=run_id, selected_rank=1, resource_id=resource_id, version_id=version_id,
                         page=12, library_scope="public", vector_score=0.81, sparse_score=4.2,
                         fused_rank_score=0.032, reranker_score=0.93, score_basis="rrf-v1",
                         recorded_at=T0 + timedelta(seconds=3)),
            EvidenceFact(model_run_id=run_id, selected_rank=2, resource_id=resource_id, version_id=version_id,
                         page=13, library_scope="public", reranker_score=0.71, score_basis="rrf-v1"),
        ),
        feedback=FeedbackFact(feedback="like", updated_at=T0 + timedelta(minutes=2)),
    )
    values.update(overrides)
    return JobTraceRecord(**values)  # type: ignore[arg-type]


def redactor(mode: str = IDENTIFIERS_ONLY) -> TraceRedactor:
    return TraceRedactor(mode=mode, pseudonym_key=KEY)  # type: ignore[arg-type]


class RecordingExporter:
    def __init__(self) -> None:
        self.traces: list[RedactedTrace] = []

    async def export(self, trace: RedactedTrace) -> None:
        self.traces.append(trace)


class BlockedExporter:
    """An exporter that never finishes -- a dead or slow tracing backend."""

    def __init__(self) -> None:
        self.started = 0
        self.release = asyncio.Event()

    async def export(self, trace: RedactedTrace) -> None:
        self.started += 1
        await self.release.wait()


class DictLoader:
    def __init__(self, records: dict[UUID, JobTraceRecord]) -> None:
        self.records = records
        self.calls: list[UUID] = []

    def load_job_trace(self, job_id: UUID) -> JobTraceRecord | None:
        self.calls.append(job_id)
        return self.records.get(job_id)


class FakeClock:
    """Moves only when the test moves it, and records every read."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.now


def sink(loader, exporter, *, capacity: int = 4, clock=None, max_age: float = 60.0, timeout: float = 10.0, mode=IDENTIFIERS_ONLY):
    return BoundedJobTraceSink(
        loader=loader, exporter=exporter, redactor=redactor(mode), capacity=capacity,
        max_age_seconds=max_age, export_timeout_seconds=timeout, clock=clock or FakeClock(),
    )


# ---------------------------------------------------------------------------
# one question -> one trace, rooted at the job, from recorded facts only
# ---------------------------------------------------------------------------


def test_one_job_builds_one_tree_rooted_at_the_job_with_children_from_recorded_rows() -> None:
    item = record()
    raw = build_job_trace(item)

    assert raw.trace_id == "fedcba9876543210fedcba9876543210", "the job's own W3C trace id is reused"
    names = [span.name for span in raw.spans]
    assert names[0] == "job" and names.count("job") == 1
    assert names.count("model_run") == 2 and names.count("evidence") == 2
    assert names.count("queue_wait") == 1 and names.count("feedback") == 1
    root = raw.spans[0]
    by_id = {span.span_id: span for span in raw.spans}
    for span in raw.spans[1:]:
        assert span.parent_span_id in by_id
    answer_span = next(span for span in raw.spans if span.name == "model_run" and span.attributes["invocation_kind"] == "answer")
    assert all(span.parent_span_id == answer_span.span_id for span in raw.spans if span.name == "evidence")
    assert all(span.parent_span_id == root.span_id for span in raw.spans if span.name in {"model_run", "queue_wait", "feedback"})
    # Rebuilding gives identical span ids, so a re-export is idempotent.
    assert [span.span_id for span in build_job_trace(item).spans] == [span.span_id for span in raw.spans]


def test_a_job_without_a_stored_traceparent_still_gets_a_stable_trace_id() -> None:
    job_id = uuid4()
    first = build_job_trace(record(job_id, traceparent=None)).trace_id
    assert first == build_job_trace(record(job_id, traceparent="garbage")).trace_id
    assert len(first) == 32 and first != "0" * 32


def test_the_exported_tree_carries_no_student_bytes_in_identifiers_only_mode() -> None:
    trace = redactor().redact_trace(build_job_trace(record()))
    assert_no_student_bytes(trace)
    assert trace is not None
    root = dict(trace.root.attributes)
    assert root["job_kind"] == "answer" and root["job_state"] == "delivered"
    assert root["refused"] is False and root["rated"] is True
    assert root["evidence_selected"] == 3 and root["valid_citation_count"] == 2
    answer = next(span for span in trace.spans if span.attributes.get("invocation_kind") == "answer")
    assert answer.attributes["input_tokens"] == 3100 and answer.attributes["output_tokens"] == 240
    assert answer.attributes["configured_model"] == "rag-query-medmo"
    assert answer.attributes["prompt_version"] == "raven-native-library-answer-v4"
    evidence = [span for span in trace.spans if span.name == "evidence"]
    assert [span.attributes["selected_rank"] for span in evidence] == [1, 2]
    assert evidence[0].attributes["reranker_score"] == 0.93
    assert "prompt_messages" not in answer.attributes


def test_a_no_context_answer_is_exported_as_a_refusal() -> None:
    trace = redactor().redact_trace(build_job_trace(record(
        answer_outcome="no_context", citation_status="not_applicable", source_count=0, model_runs=(), evidence=(),
        feedback=None,
    )))
    assert trace is not None
    assert trace.root.attributes["refused"] is True and trace.root.attributes["rated"] is False


def test_full_mode_exports_text_only_through_the_closed_text_keys() -> None:
    trace = redactor(FULL).redact_trace(build_job_trace(record()))
    assert trace is not None
    assert QUESTION in trace.root.attributes["question_text"]
    assert trace.root.attributes["answer_text"] == ANSWER
    for span in trace.spans:
        for key, value in span.attributes.items():
            if isinstance(value, str) and (QUESTION in value or ARABIC in value or ANSWER in value):
                assert key in {"question_text", "answer_text"}, key


# ---------------------------------------------------------------------------
# bounded, drop-when-full, never blocks
# ---------------------------------------------------------------------------


def test_submit_is_synchronous_and_a_full_queue_drops_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    exporter = BlockedExporter()
    bounded = sink(DictLoader({}), exporter, capacity=2, clock=clock)
    assert not inspect.iscoroutinefunction(bounded.submit_job_completed)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("submit_job_completed slept or waited")

    monkeypatch.setattr(time, "sleep", forbidden)
    monkeypatch.setattr(asyncio, "sleep", forbidden)
    assert bounded.submit_job_completed(uuid4()) is True
    assert bounded.submit_job_completed(str(uuid4())) is True
    for _ in range(1_000):
        assert bounded.submit_job_completed(uuid4()) is False
    assert bounded.counters.submitted == 2
    assert bounded.counters.dropped_full == 1_000
    assert bounded.pending() == 2
    # The fake clock never moved: 1,002 submissions consumed zero time and
    # read the clock once each -- nothing waited for space.
    assert clock.now == 1_000.0 and clock.reads == 1_002
    assert exporter.started == 0


def test_submit_never_raises_on_garbage() -> None:
    bounded = sink(DictLoader({}), RecordingExporter())
    for garbage in (None, "", QUESTION, 12, object()):
        assert bounded.submit_job_completed(garbage) is False  # type: ignore[arg-type]
    assert bounded.counters.dropped_invalid == 5 and bounded.pending() == 0


def test_a_stale_submission_is_dropped_by_age_on_the_fake_clock_without_loading() -> None:
    clock = FakeClock()
    loader = DictLoader({})
    bounded = sink(loader, RecordingExporter(), clock=clock, max_age=60.0)
    bounded.submit_job_completed(uuid4())
    clock.now += 61.0
    assert asyncio.run(bounded.drain_once()) == 1
    assert bounded.counters.dropped_stale == 1 and loader.calls == []


def test_drain_loads_builds_redacts_and_exports_one_trace_per_job() -> None:
    first, second = record(), record()
    loader = DictLoader({first.job_id: first, second.job_id: second})
    exporter = RecordingExporter()
    bounded = sink(loader, exporter)
    for item in (first, second):
        bounded.submit_job_completed(item.job_id)
    bounded.submit_job_completed(uuid4())  # unknown job: loader returns None

    assert asyncio.run(bounded.drain_once()) == 3
    assert [trace.root.attributes["job_id"] for trace in exporter.traces] == [str(first.job_id), str(second.job_id)]
    assert bounded.counters.exported == 2 and bounded.counters.not_found == 1
    for trace in exporter.traces:
        assert_no_student_bytes(trace)


def test_a_hung_exporter_is_bounded_by_the_export_timeout() -> None:
    item = record()
    exporter = BlockedExporter()
    bounded = sink(DictLoader({item.job_id: item}), exporter, timeout=0.01)
    bounded.submit_job_completed(item.job_id)
    assert asyncio.run(bounded.drain_once()) == 1
    assert exporter.started == 1 and bounded.counters.failed == 1 and bounded.counters.exported == 0


def test_a_failing_loader_or_exporter_is_counted_and_never_propagates() -> None:
    class Exploding:
        def load_job_trace(self, job_id: UUID) -> JobTraceRecord | None:
            raise RuntimeError("database unavailable")

    bounded = sink(Exploding(), RecordingExporter())
    bounded.submit_job_completed(uuid4())
    assert asyncio.run(bounded.drain_once()) == 1
    assert bounded.counters.failed == 1


def test_the_drain_loop_does_not_hold_up_concurrent_work_while_the_exporter_hangs() -> None:
    async def scenario() -> tuple[int, int]:
        item = record()
        exporter = BlockedExporter()
        bounded = sink(DictLoader({item.job_id: item}), exporter, capacity=1, timeout=30.0)
        heartbeats = 0
        async with running_job_trace_sink(bounded):
            bounded.submit_job_completed(item.job_id)
            for _ in range(50):
                heartbeats += 1
                # A request path keeps submitting while the backend hangs.
                bounded.submit_job_completed(uuid4())
                await asyncio.sleep(0)
            while exporter.started == 0:
                await asyncio.sleep(0)
        return heartbeats, bounded.counters.dropped_full

    heartbeats, dropped = asyncio.run(scenario())
    assert heartbeats == 50
    assert dropped >= 49


def test_the_drain_loop_stops_with_its_context() -> None:
    async def scenario() -> int:
        bounded = sink(DictLoader({}), RecordingExporter())
        before = len(asyncio.all_tasks())
        async with running_job_trace_sink(bounded):
            assert len(asyncio.all_tasks()) == before + 1
        await asyncio.sleep(0)
        return len(asyncio.all_tasks()) - before

    assert asyncio.run(scenario()) == 0


def test_the_null_sink_starts_no_task_and_queues_nothing() -> None:
    async def scenario() -> int:
        before = len(asyncio.all_tasks())
        async with running_job_trace_sink(NULL_JOB_TRACE_SINK) as active:
            assert active is NULL_JOB_TRACE_SINK
            assert active.submit_job_completed(uuid4()) is False
            return len(asyncio.all_tasks()) - before

    assert asyncio.run(scenario()) == 0


# ---------------------------------------------------------------------------
# disabled by default: nothing is constructed
# ---------------------------------------------------------------------------


def test_no_exporter_or_loader_is_constructed_when_tracing_is_disabled_which_is_the_default() -> None:
    constructed: list[str] = []

    def loader_factory():
        constructed.append("loader")
        return DictLoader({})

    def exporter_factory(_settings):
        constructed.append("exporter")
        return RecordingExporter()

    for environ in (
        {},
        {"RAG_TRACE_EXPORT_ENABLED": "false"},
        {"RAG_TRACE_EXPORT_ENABLED": "", "RAG_TRACE_ENDPOINT": "https://api.smith.langchain.com"},
    ):
        result = job_trace_sink_from_environment(
            loader_factory=loader_factory, exporter_factory=exporter_factory, environ=environ
        )
        assert result is NULL_JOB_TRACE_SINK and isinstance(result, NullJobTraceSink)
    assert constructed == []


def test_the_process_environment_default_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RAG_TRACE_EXPORT_ENABLED", "RAG_TRACE_ENDPOINT", "RAG_TRACE_REDACTION_MODE", "RAG_TRACE_PSEUDONYM_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert job_trace_sink_from_environment(loader_factory=None, exporter_factory=None) is NULL_JOB_TRACE_SINK


def _enabled_environ(tmp_path: Path) -> dict[str, str]:
    key = tmp_path / "key"
    key.write_bytes(KEY)
    key.chmod(0o600)
    return {
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
        "RAG_TRACE_PSEUDONYM_KEY_FILE": str(key),
    }


def test_enabling_tracing_without_an_approved_exporter_refuses_startup(tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match="pending decisions"):
        job_trace_sink_from_environment(loader_factory=lambda: DictLoader({}), exporter_factory=None, environ=_enabled_environ(tmp_path))
    with pytest.raises(TraceConfigurationRefused, match="loader"):
        job_trace_sink_from_environment(
            loader_factory=None, exporter_factory=lambda _s: RecordingExporter(), environ=_enabled_environ(tmp_path)
        )


def test_enabled_with_both_ports_builds_a_bounded_sink(tmp_path: Path) -> None:
    built = job_trace_sink_from_environment(
        loader_factory=lambda: DictLoader({}), exporter_factory=lambda _s: NullTraceExporter(),
        environ={**_enabled_environ(tmp_path), "RAG_TRACE_QUEUE_CAPACITY": "7"},
    )
    assert isinstance(built, BoundedJobTraceSink) and built.capacity == 7


def test_the_exporter_port_receives_only_redacted_traces() -> None:
    signature = inspect.signature(TraceExporter.export)
    assert signature.parameters["trace"].annotation in {"RedactedTrace", RedactedTrace}
    assert isinstance(NullTraceExporter(), TraceExporter)


# ---------------------------------------------------------------------------
# mutation check: bypass the boundary in the seam, the leak check must fail
# ---------------------------------------------------------------------------


def test_bypassing_the_redactor_in_the_seam_makes_the_leak_check_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    from scr.trace_redaction import TraceRedactor as Boundary

    monkeypatch.setattr(Boundary, "redact_attributes", lambda self, attributes: dict(attributes))
    item = record()
    exporter = RecordingExporter()
    bounded = sink(DictLoader({item.job_id: item}), exporter)
    bounded.submit_job_completed(item.job_id)
    asyncio.run(bounded.drain_once())
    assert len(exporter.traces) == 1
    with pytest.raises(AssertionError):
        assert_no_student_bytes(exporter.traces[0])


def test_module_exports_are_the_documented_seam() -> None:
    assert set(export.__all__) >= {
        "BoundedJobTraceSink", "JobTraceLoader", "JobTraceRecord", "JobTraceSink", "NULL_JOB_TRACE_SINK",
        "NullTraceExporter", "TraceExporter", "build_job_trace", "job_trace_sink_from_environment",
        "running_job_trace_sink",
    }
