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
RAW_COMPLETION = '  {"answer":"provider output before rendering"}\n'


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
                raw_completion=RAW_COMPLETION,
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
    for name in (
        "RAG_TRACE_EXPORT_ENABLED", "RAG_TRACE_ENDPOINT", "RAG_TRACE_REDACTION_MODE", "RAG_TRACE_PSEUDONYM_KEY_FILE",
        "RAG_TRACE_CLOUD_FULL_TEXT", "LANGSMITH_ENDPOINT",
    ):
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
    with pytest.raises(TraceConfigurationRefused, match="no trace exporter backend"):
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


# ---------------------------------------------------------------------------
# M8.1: per-stage spans from the in-process fact buffer
# ---------------------------------------------------------------------------

from scr.trace_export import (  # noqa: E402 - grouped with the M8.1 tests
    INGESTION_CHUNK_TEXT_LIMIT,
    MAX_INGESTION_CHUNK_SPANS,
    NULL_INGESTION_TRACE_SINK,
    BoundedIngestionTraceSink,
    IngestionChunkFact,
    IngestionTraceRecord,
    JobTraceFactBuffer,
    StageTimingFact,
    build_ingestion_trace,
    ingestion_trace_sink_from_environment,
)
import scr.operational_metrics as operational_metrics  # noqa: E402


def _stage(name: str, start_ms: int, end_ms: int, outcome: str = "success") -> StageTimingFact:
    return StageTimingFact(
        stage=name, started_at=T0 + timedelta(milliseconds=start_ms), ended_at=T0 + timedelta(milliseconds=end_ms),
        outcome=outcome,
    )


def staged_record(**overrides: object) -> JobTraceRecord:
    base = record()
    evidence = tuple(
        EvidenceFact(
            model_run_id=item.model_run_id, selected_rank=item.selected_rank, resource_id=item.resource_id,
            version_id=item.version_id, page=item.page, library_scope=item.library_scope,
            vector_score=item.vector_score, reranker_score=item.reranker_score, score_basis=item.score_basis,
            cited=item.selected_rank == 1, chunk_index=item.selected_rank + 10, pages=(item.page or 0,),
            chunk_text=f"{ANSWER} chunk {item.selected_rank}", text_origin="extraction_manifest",
            source_title=FILE_NAME, source_name=FILE_NAME,
        )
        for item in base.evidence
    )
    values: dict[str, object] = dict(
        evidence=evidence,
        query_rewrite_status="rewrite_used",
        search_query=f"rewritten {QUESTION}",
        rewritten_query=f"rewritten {QUESTION}",
        stage_timings=(
            _stage("retrieval", 420, 950), _stage("embedding", 430, 520), _stage("qdrant_search", 530, 600),
            _stage("rerank", 610, 900), _stage("neighbor_lookup", 905, 940), _stage("delivery", 3_100, 3_900),
        ),
    )
    values.update(overrides)
    from dataclasses import replace as _replace

    return _replace(base, **values)  # type: ignore[arg-type]


def test_observed_stages_become_children_and_evidence_moves_under_retrieval() -> None:
    raw = build_job_trace(staged_record())
    by_name: dict[str, list] = {}
    for span in raw.spans:
        by_name.setdefault(span.name, []).append(span)
    root = raw.spans[0]
    retrieval = by_name["retrieval"][0]
    assert retrieval.parent_span_id == root.span_id
    for name in ("embedding", "qdrant_search", "rerank", "neighbor_lookup"):
        assert by_name[name][0].parent_span_id == retrieval.span_id, name
    assert all(span.parent_span_id == retrieval.span_id for span in by_name["evidence"])
    prompt = by_name["prompt_build"][0]
    answer = next(span for span in by_name["model_run"] if span.attributes["invocation_kind"] == "answer")
    assert prompt.parent_span_id == root.span_id
    assert prompt.start == retrieval.end and prompt.end == answer.start
    assert by_name["delivery"][0].attributes["duration_ms"] == 800
    assert by_name["rerank"][0].attributes["duration_ms"] == 290


def test_full_mode_carries_the_question_rewrite_chunks_prompt_and_answer() -> None:
    trace = redactor(FULL).redact_trace(build_job_trace(staged_record()))
    assert trace is not None
    root = dict(trace.root.attributes)
    assert root["search_query"] == f"rewritten {QUESTION}" and root["rewritten_query"] == f"rewritten {QUESTION}"
    assert root["query_rewrite_status"] == "rewrite_used"
    evidence = [span for span in trace.spans if span.name == "evidence"]
    assert [span.attributes["cited"] for span in evidence] == [True, False]
    assert evidence[0].attributes["chunk_text"] == f"{ANSWER} chunk 1"
    assert evidence[0].attributes["source_title"] == FILE_NAME and evidence[0].attributes["chunk_index"] == 11
    prompt = next(span for span in trace.spans if span.name == "prompt_build")
    assert [dict(item) for item in prompt.attributes["prompt_messages"]][1]["content"] == ARABIC
    assert prompt.attributes["prompt_message_count"] == 2


def test_identifiers_only_drops_every_new_text_but_keeps_the_new_numbers() -> None:
    trace = redactor().redact_trace(build_job_trace(staged_record()))
    assert_no_student_bytes(trace)
    assert trace is not None
    evidence = [span for span in trace.spans if span.name == "evidence"]
    assert evidence[0].attributes["cited"] is True and evidence[0].attributes["chunk_index"] == 11
    assert "chunk_text" not in evidence[0].attributes and "source_title" not in evidence[0].attributes
    assert {span.name for span in trace.spans} >= {"retrieval", "embedding", "qdrant_search", "rerank", "prompt_build", "delivery"}


def test_without_observed_stages_the_tree_is_the_p11_tree() -> None:
    names = [span.name for span in build_job_trace(record()).spans]
    assert "retrieval" not in names and "delivery" not in names and "embedding" not in names
    assert names.count("prompt_build") == 1


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def test_the_fact_buffer_maps_safe_metric_events_to_stage_spans() -> None:
    clock = _Clock()
    buffer = JobTraceFactBuffer(clock=clock)
    job_id = uuid4()
    clock.now = T0 + timedelta(seconds=1)
    buffer.observe_safe_event({"event": "stage_end", "stage": "query_embedding", "job_id": str(job_id), "duration_ms": 90, "outcome": "success"})
    buffer.observe_safe_event({"event": "stage_failure", "stage": "rerank", "job_id": str(job_id), "duration_ms": 40, "outcome": "failure"})
    buffer.observe_safe_event({"event": "stage_end", "stage": "job_delivery", "job_phase": "delivery_callback", "job_id": str(job_id), "duration_ms": 300})
    clock.now = T0 + timedelta(seconds=2)
    buffer.observe_safe_event({"event": "stage_end", "stage": "job_delivery", "job_phase": "delivery_receipt", "job_id": str(job_id), "duration_ms": 20})
    # ignored: a begin event, an unknown stage, no job, a bad duration, another job's garbage
    buffer.observe_safe_event({"event": "stage_begin", "stage": "rerank", "job_id": str(job_id), "duration_ms": 1})
    buffer.observe_safe_event({"event": "stage_end", "stage": "sql_query", "job_id": str(job_id), "duration_ms": 1})
    buffer.observe_safe_event({"event": "stage_end", "stage": "rerank", "duration_ms": 1})
    buffer.observe_safe_event({"event": "stage_end", "stage": "rerank", "job_id": str(job_id), "duration_ms": -1})
    buffer.observe_safe_event({"event": "stage_end", "stage": "rerank", "job_id": QUESTION, "duration_ms": 1})
    buffer.observe_safe_event(None)  # type: ignore[arg-type]
    buffer.record_retrieval_query(job_id, search_query=QUESTION, query_rewrite_status="deterministic_baseline")
    facts = buffer.take(job_id)
    assert facts is not None and buffer.take(job_id) is None
    applied = facts.apply(record(job_id))
    stages = {stage.stage: stage for stage in applied.stage_timings}
    assert set(stages) == {"embedding", "rerank", "delivery"}
    assert stages["rerank"].outcome == "failure"
    assert stages["delivery"].started_at == T0 + timedelta(milliseconds=700)
    assert stages["delivery"].ended_at == T0 + timedelta(seconds=2)
    assert applied.search_query == QUESTION and applied.rewritten_query is None


def test_the_fact_buffer_is_bounded_and_evicts_the_oldest_job() -> None:
    buffer = JobTraceFactBuffer(max_jobs=3, max_stages_per_job=2)
    jobs = [uuid4() for _ in range(5)]
    for job_id in jobs:
        for _ in range(10):
            buffer.observe_safe_event({"event": "stage_end", "stage": "rerank", "job_id": str(job_id), "duration_ms": 5})
    assert len(buffer) == 3
    assert buffer.take(jobs[0]) is None and buffer.take(jobs[1]) is None
    kept = buffer.take(jobs[4])
    assert kept is not None and len(kept.stages) == 2


def test_the_drain_merges_in_process_facts_into_the_loaded_record() -> None:
    item = record()
    exporter = RecordingExporter()
    bounded = sink(DictLoader({item.job_id: item}), exporter, mode=FULL)
    bounded.record_retrieval_query(item.job_id, search_query=f"{QUESTION} rewritten", query_rewrite_status="rewrite_used")
    bounded.observe_safe_event({"event": "stage_end", "stage": "library_retrieval", "job_id": str(item.job_id), "duration_ms": 500})
    bounded.submit_job_completed(item.job_id)
    assert asyncio.run(bounded.drain_once()) == 1
    trace = exporter.traces[0]
    assert trace.root.attributes["rewritten_query"] == f"{QUESTION} rewritten"
    assert any(span.name == "retrieval" for span in trace.spans)
    assert len(bounded.facts) == 0, "facts are consumed with the trace"


def test_the_running_sink_observes_metric_events_only_while_it_runs() -> None:
    async def scenario() -> tuple[bool, bool]:
        bounded = sink(DictLoader({}), RecordingExporter())
        job_id = uuid4()
        async with running_job_trace_sink(bounded):
            registered = bounded.observe_safe_event in operational_metrics._event_observers
            operational_metrics.observe_safe_event({"event": "stage_end", "stage": "rerank", "job_id": str(job_id), "duration_ms": 3})
        removed = bounded.observe_safe_event not in operational_metrics._event_observers
        facts = bounded.facts.take(job_id)
        assert facts is not None and facts.stages[0].stage == "rerank"
        return registered, removed

    assert asyncio.run(scenario()) == (True, True)


def test_a_failing_observer_never_reaches_the_metric_caller() -> None:
    def explode(_payload):
        raise RuntimeError("observer failure")

    operational_metrics.add_safe_event_observer(explode)
    try:
        operational_metrics.observe_safe_event({"event": "stage_end", "stage": "rerank"})
    finally:
        operational_metrics.remove_safe_event_observer(explode)
    assert explode not in operational_metrics._event_observers


def test_the_null_sink_accepts_a_retrieval_query_and_keeps_nothing() -> None:
    assert NULL_JOB_TRACE_SINK.record_retrieval_query(uuid4(), search_query=QUESTION, query_rewrite_status="rewrite_used") is None


# ---------------------------------------------------------------------------
# M8.1: library ingestion traces
# ---------------------------------------------------------------------------


def ingestion_record(**overrides: object) -> IngestionTraceRecord:
    chunks = tuple(
        IngestionChunkFact(index=index, text=(f"{ARABIC} {index} " * 400), characters=len(f"{ARABIC} {index} " * 400),
                           token_count=200 + index, page=index + 1, pages=(index + 1,))
        for index in range(3)
    )
    values: dict[str, object] = dict(
        job_id=uuid4(), kind="index", resource_id=uuid4(), version_id=uuid4(), scope="private",
        owner_user_id=STUDENT, index_profile="hybrid-v1", source_kind="file", source_name=FILE_NAME,
        source_media_type="application/pdf", traceparent=TRACEPARENT, attempts=1,
        started_at=T0, completed_at=T0 + timedelta(seconds=30), outcome="completed",
        extracted_characters=9_000, chunk_count=3, chunks=chunks,
        stages=(
            _stage("extraction", 100, 4_000), _stage("embeddings", 4_100, 20_000),
            _stage("qdrant_upsert", 20_100, 21_000), _stage("publish", 21_100, 21_500),
        ),
    )
    values.update(overrides)
    return IngestionTraceRecord(**values)  # type: ignore[arg-type]


def test_an_ingestion_attempt_builds_one_tree_with_its_chunks() -> None:
    item = ingestion_record()
    raw = build_ingestion_trace(item)
    assert raw.trace_id == "fedcba9876543210fedcba9876543210"
    names = [span.name for span in raw.spans]
    assert names == ["ingestion_job", "extraction", "chunking", "chunk", "chunk", "chunk", "embeddings", "qdrant_upsert", "publish"]
    by_id = {span.span_id: span for span in raw.spans}
    assert by_id[raw.spans[2].parent_span_id].name == "extraction"
    assert all(by_id[span.parent_span_id].name == "chunking" for span in raw.spans if span.name == "chunk")
    chunk = raw.spans[3].attributes
    assert len(chunk["chunk_text"]) == INGESTION_CHUNK_TEXT_LIMIT
    assert chunk["chunk_characters"] > INGESTION_CHUNK_TEXT_LIMIT and chunk["pages"] == (1,)
    assert raw.spans[0].attributes["chunk_count"] == 3
    # A retry gets its own span ids; a rebuild of the same attempt does not.
    assert build_ingestion_trace(item).spans[0].span_id == raw.spans[0].span_id
    assert build_ingestion_trace(ingestion_record(job_id=item.job_id, attempts=2)).spans[0].span_id != raw.spans[0].span_id


def test_ingestion_full_mode_keeps_chunk_text_and_identifiers_only_keeps_none() -> None:
    full = redactor(FULL).redact_trace(build_ingestion_trace(ingestion_record()))
    assert full is not None
    chunks = [span for span in full.spans if span.name == "chunk"]
    assert len(chunks) == 3 and ARABIC in chunks[0].attributes["chunk_text"]
    assert full.root.attributes["source_name"] == FILE_NAME
    assert "student_pseudonym" in full.root.attributes and STUDENT not in str(full.root.attributes)
    plain = redactor().redact_trace(build_ingestion_trace(ingestion_record()))
    assert_no_student_bytes(plain)
    assert plain is not None and [span.attributes["token_count"] for span in plain.spans if span.name == "chunk"] == [200, 201, 202]


def test_a_failed_ingestion_attempt_is_traced_with_its_code() -> None:
    trace = redactor().redact_trace(build_ingestion_trace(ingestion_record(
        outcome="failed", failure_code="embedding_unavailable", stages=(_stage("extraction", 0, 10),),
    )))
    assert trace is not None
    assert trace.root.attributes["ingestion_outcome"] == "failed"
    assert trace.root.attributes["ingestion_failure_code"] == "embedding_unavailable"
    assert [span.name for span in trace.spans].count("embeddings") == 0


def test_chunk_spans_are_capped_but_the_count_is_not() -> None:
    many = tuple(IngestionChunkFact(index=index, text="x", characters=1) for index in range(MAX_INGESTION_CHUNK_SPANS + 25))
    raw = build_ingestion_trace(ingestion_record(chunks=many, chunk_count=len(many)))
    assert sum(span.name == "chunk" for span in raw.spans) == MAX_INGESTION_CHUNK_SPANS
    assert raw.spans[0].attributes["chunk_count"] == MAX_INGESTION_CHUNK_SPANS + 25


class RecordingSyncExporter:
    def __init__(self, *, explode: bool = False) -> None:
        self.traces: list[RedactedTrace] = []
        self.explode = explode
        self.closed = False

    def export_sync(self, trace: RedactedTrace) -> None:
        if self.explode:
            raise RuntimeError("langsmith is down")
        self.traces.append(trace)

    def close(self) -> None:
        self.closed = True


def test_the_ingestion_sink_drops_when_full_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = RecordingSyncExporter()
    bounded = BoundedIngestionTraceSink(exporter=exporter, redactor=redactor(FULL), capacity=2)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("submit_ingestion slept or waited")

    monkeypatch.setattr(time, "sleep", forbidden)
    assert bounded.submit_ingestion(ingestion_record()) is True
    assert bounded.submit_ingestion(ingestion_record()) is True
    for _ in range(100):
        assert bounded.submit_ingestion(ingestion_record()) is False
    assert bounded.submit_ingestion(QUESTION) is False  # type: ignore[arg-type]
    assert bounded.counters.dropped_full == 100 and bounded.counters.dropped_invalid == 1
    assert bounded.drain_once() == 2 and len(exporter.traces) == 2 and bounded.counters.exported == 2


def test_a_dead_backend_is_counted_and_never_reaches_the_worker() -> None:
    bounded = BoundedIngestionTraceSink(exporter=RecordingSyncExporter(explode=True), redactor=redactor(), capacity=4)
    bounded.submit_ingestion(ingestion_record())
    assert bounded.drain_once() == 1 and bounded.counters.failed == 1


def test_the_ingestion_drain_thread_exports_and_stops() -> None:
    exporter = RecordingSyncExporter()
    bounded = BoundedIngestionTraceSink(exporter=exporter, redactor=redactor(), capacity=4, poll_seconds=0.01)
    bounded.start()
    bounded.submit_ingestion(ingestion_record())
    deadline = time.monotonic() + 5
    while not exporter.traces and time.monotonic() < deadline:
        time.sleep(0.01)
    bounded.close()
    assert len(exporter.traces) == 1 and exporter.closed is True
    assert bounded._thread is not None and not bounded._thread.is_alive()


def test_ingestion_tracing_is_off_by_default_and_needs_an_exporter(tmp_path: Path) -> None:
    called: list[str] = []

    def factory(_settings):
        called.append("exporter")
        return RecordingSyncExporter()

    assert ingestion_trace_sink_from_environment(exporter_factory=factory, environ={}) is NULL_INGESTION_TRACE_SINK
    assert called == []
    assert NULL_INGESTION_TRACE_SINK.submit_ingestion(ingestion_record()) is False
    with pytest.raises(TraceConfigurationRefused, match="no trace exporter backend"):
        ingestion_trace_sink_from_environment(exporter_factory=None, environ=_enabled_environ(tmp_path))
    built = ingestion_trace_sink_from_environment(exporter_factory=factory, environ=_enabled_environ(tmp_path))
    try:
        assert isinstance(built, BoundedIngestionTraceSink) and called == ["exporter"]
    finally:
        built.close()


# ---------------------------------------------------------------------------
# M8.2: model runs captured in process (``model_runs`` was dropped)
# ---------------------------------------------------------------------------


def test_model_runs_reach_the_record_through_the_fact_buffer_bounded_per_job() -> None:
    from scr.trace_export import JobTraceFactBuffer, JobTraceRecord, ModelRunFact

    buffer = JobTraceFactBuffer()
    job_id = uuid4()
    runs = [ModelRunFact(run_id=uuid4(), invocation_kind="answer", outcome="succeeded", max_tokens=16) for _ in range(20)]
    for run in runs:
        buffer.record_model_run(str(job_id), run)
    buffer.record_model_run(job_id, object())      # not a fact: ignored
    buffer.record_model_run(None, runs[0])          # no job id: ignored
    buffer.record_model_run("not-a-uuid", runs[0])  # never raises
    facts = buffer.take(job_id)
    assert facts is not None and facts.model_runs == runs[:16]
    record = facts.apply(JobTraceRecord(
        job_id=job_id, kind="answer", state="delivered", owner_user_id="o", site="s", channel_id="c", question_message_id="q",
    ))
    assert record.model_runs == tuple(runs[:16])
    assert NULL_JOB_TRACE_SINK.record_model_run(job_id, runs[0]) is None


def test_a_model_run_span_carries_the_request_parameters() -> None:
    from scr.trace_export import JobTraceRecord, ModelRunFact, build_job_trace

    job_id = uuid4()
    now = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    trace = build_job_trace(JobTraceRecord(
        job_id=job_id, kind="answer", state="delivered", owner_user_id="o", site="s", channel_id="c",
        question_message_id="q", accepted_at=now,
        model_runs=(ModelRunFact(
            run_id=uuid4(), invocation_kind="answer", outcome="succeeded", started_at=now, completed_at=now,
            max_tokens=512, temperature=0.2, has_image=False,
        ),),
    ))
    (span,) = [item for item in trace.spans if item.name == "model_run"]
    assert (span.attributes["max_tokens"], span.attributes["temperature"], span.attributes["has_image"]) == (512, 0.2, False)


# ---------------------------------------------------------------------------
# Tracing coverage (2026-11-01): request entry, cold-start wait, candidates
# ---------------------------------------------------------------------------

from scr.trace_export import (  # noqa: E402
    COLD_START_FAILURE_KIND,
    NeighborMergeFact,
    RequeueFact,
    RerankCandidateFact,
    RetrievalTraceFacts,
    SearchCandidateFact,
)


def _candidate_facts(evidence: tuple[EvidenceFact, ...]) -> RetrievalTraceFacts:
    point_one, point_two, point_dropped = uuid4(), uuid4(), uuid4()
    first = evidence[0]
    return RetrievalTraceFacts(
        search_candidate_count=27,
        search=(
            SearchCandidateFact(rank=1, point_id=point_one, resource_id=first.resource_id, version_id=first.version_id,
                                chunk_index=41, page=12, vector_score=0.81, sparse_score=4.2, fused_rank_score=0.032,
                                chunk_text=f"{ARABIC} candidate one"),
            SearchCandidateFact(rank=2, point_id=point_dropped, resource_id=first.resource_id, version_id=first.version_id,
                                chunk_index=7, page=2, vector_score=0.79, chunk_text=f"{QUESTION} candidate two"),
            SearchCandidateFact(rank=3, point_id=point_two, resource_id=first.resource_id, version_id=first.version_id,
                                chunk_index=42, page=13, vector_score=0.7),
        ),
        rerank=(
            RerankCandidateFact(rank=1, rerank_rank=1, decision="kept", selected_rank=1, point_id=point_one,
                                chunk_index=41, reranker_score=3.1, reranker_relevance=0.957),
            RerankCandidateFact(rank=2, rerank_rank=3, decision="dropped", drop_reason="keep_limit",
                                point_id=point_dropped, chunk_index=7, reranker_score=-2.0),
            RerankCandidateFact(rank=3, rerank_rank=2, decision="kept", selected_rank=2, point_id=point_two,
                                chunk_index=42, reranker_score=1.5),
        ),
        neighbors=(NeighborMergeFact(selected_rank=1, seed_chunk_index=41, chunk_indexes=(40, 41, 42), point_id=point_one),),
    )


def coverage_record(**overrides: object) -> JobTraceRecord:
    from dataclasses import replace as _replace

    base = staged_record()
    facts = _candidate_facts(base.evidence)
    # The evidence rows as the loader returns them in identifiers_only mode:
    # point id known, chunk index not read from the manifest.
    evidence = tuple(
        _replace(item, point_id=facts.rerank[0 if item.selected_rank == 1 else 2].point_id, chunk_index=None)
        for item in base.evidence
    )
    values: dict[str, object] = dict(
        evidence=evidence,
        retrieval_candidates=facts,
        request_channel="raven",
        message_created_at=T0 - timedelta(seconds=2),
        attempts=3,
        generation_started_at=T0 + timedelta(minutes=3),
        completed_at=T0 + timedelta(minutes=3, seconds=6),
        requeues=(
            RequeueFact(COLD_START_FAILURE_KIND, T0 + timedelta(seconds=1), T0 + timedelta(seconds=91)),
            RequeueFact("channel_busy", T0 + timedelta(seconds=92), T0 + timedelta(seconds=93)),
            RequeueFact(COLD_START_FAILURE_KIND, T0 + timedelta(seconds=95), T0 + timedelta(seconds=175)),
        ),
    )
    values.update(overrides)
    return _replace(base, **values)  # type: ignore[arg-type]


def _spans(trace) -> dict[str, list]:
    found: dict[str, list] = {}
    for span in trace.spans:
        found.setdefault(span.name, []).append(span)
    return found


def test_the_root_shows_where_and_when_the_student_asked_and_the_wait_before_generation() -> None:
    for mode in (IDENTIFIERS_ONLY, FULL):
        trace = redactor(mode).redact_trace(build_job_trace(coverage_record()))
        assert trace is not None
        root = dict(trace.root.attributes)
        assert root["request_channel"] == "raven"
        assert root["message_created_at"] == "2026-10-06T08:59:58.000Z"
        assert root["job_accepted_at"] == "2026-10-06T09:00:00.000Z"
        assert root["message_to_accept_ms"] == 2_000
        assert root["message_to_complete_ms"] == 188_000
        # From the first acceptance, so the 3-minute cold start is inside it.
        assert root["pre_generation_wait_ms"] == 180_000 and root["reschedule_count"] == 2
        # Identity stays a keyed pseudonym exactly as before.
        assert "student_pseudonym" in root and STUDENT not in repr(root)
    mobile = redactor().redact_trace(build_job_trace(coverage_record(request_channel="mobile")))
    assert mobile is not None and mobile.root.attributes["request_channel"] == "mobile"
    # A clock skew that puts the message after acceptance is dropped, not exported negative.
    skewed = redactor().redact_trace(build_job_trace(coverage_record(message_created_at=T0 + timedelta(seconds=5))))
    assert skewed is not None and "message_to_accept_ms" not in skewed.root.attributes


def test_cold_model_requeues_become_one_wait_span_with_its_total_and_count() -> None:
    trace = redactor().redact_trace(build_job_trace(coverage_record()))
    assert trace is not None
    (wait,) = _spans(trace)["model_cold_start_wait"]
    assert wait.parent_span_id == trace.root.span_id
    # First cold requeue (T0+1 s) to the start of generation (T0+180 s); the
    # channel_busy requeue in between is not a cold start and is not counted.
    assert wait.attributes["cold_start_reschedules"] == 2
    assert wait.attributes["cold_start_wait_ms"] == 179_000 == wait.attributes["duration_ms"]
    assert wait.start_time_utc == "2026-10-06T09:00:01.000Z" and wait.end_time_utc == "2026-10-06T09:03:00.000Z"
    # Without generation (the job failed while waiting) it ends when the last
    # cold requeue made the job claimable again.
    failed = build_job_trace(coverage_record(generation_started_at=None))
    (span,) = [item for item in failed.spans if item.name == "model_cold_start_wait"]
    assert span.end == T0 + timedelta(seconds=175)
    no_cold = build_job_trace(coverage_record(requeues=(RequeueFact("channel_busy", T0, T0),)))
    assert "model_cold_start_wait" not in [item.name for item in no_cold.spans]


def test_the_cold_start_kind_is_the_dispatcher_one() -> None:
    from scr.DB.crud.jobs import MODEL_WAIT_FAILURE_KINDS as REPOSITORY_KINDS
    from scr.integrations.raven_job_service import CAPACITY_MODEL_FAILURE_KIND, COLD_MODEL_FAILURE_KIND
    from scr.trace_export import CAPACITY_FAILURE_KIND, MODEL_WAIT_FAILURE_KINDS

    assert COLD_START_FAILURE_KIND == COLD_MODEL_FAILURE_KIND
    assert CAPACITY_FAILURE_KIND == CAPACITY_MODEL_FAILURE_KIND
    assert MODEL_WAIT_FAILURE_KINDS == REPOSITORY_KINDS


def test_the_file_staging_kinds_mirror_the_repository_and_are_not_a_model_wait() -> None:
    """B9 (release 2026-11-08): a file wait is a queue wait, never ``model_cold_start_wait``."""
    from scr.DB.crud.jobs import QUEUE_WAIT_FAILURE_KINDS as REPOSITORY_QUEUE_KINDS
    from scr.DB.schemas.pending_files import FILE_STAGING_FAILED_FAILURE_KIND as FAILED
    from scr.DB.schemas.pending_files import FILE_STAGING_FAILURE_KIND as STAGING
    from scr.trace_export import FILE_STAGING_FAILED_FAILURE_KIND, FILE_STAGING_FAILURE_KIND, QUEUE_WAIT_FAILURE_KINDS
    from scr.trace_redaction import _TRACE_FAILURE_KINDS

    assert (FILE_STAGING_FAILURE_KIND, FILE_STAGING_FAILED_FAILURE_KIND) == (STAGING, FAILED)
    assert QUEUE_WAIT_FAILURE_KINDS == REPOSITORY_QUEUE_KINDS
    assert {STAGING, FAILED} <= _TRACE_FAILURE_KINDS
    waited = build_job_trace(coverage_record(requeues=(RequeueFact(STAGING, T0, T0 + timedelta(seconds=5)),)))
    assert "model_cold_start_wait" not in [item.name for item in waited.spans]


def test_capacity_requeues_join_the_one_model_wait_span_with_their_own_count() -> None:
    """The durable answer queue (2026-11-01): a busy GPU is a wait like a cold one."""
    record = coverage_record(requeues=(
        RequeueFact("model_capacity", T0 + timedelta(seconds=1), T0 + timedelta(seconds=6)),
        RequeueFact("model_cold_start", T0 + timedelta(seconds=6), T0 + timedelta(seconds=16)),
        RequeueFact("model_capacity", T0 + timedelta(seconds=16), T0 + timedelta(seconds=46)),
    ))
    trace = redactor().redact_trace(build_job_trace(record))
    assert trace is not None
    (wait,) = _spans(trace)["model_cold_start_wait"]
    assert wait.attributes["capacity_reschedules"] == 2
    assert wait.attributes["cold_start_reschedules"] == 1
    # From the first model-wait requeue (T0+1 s) to the start of generation (T0+180 s).
    assert wait.attributes["cold_start_wait_ms"] == 179_000


def test_search_and_rerank_candidates_reach_their_stage_spans_in_full_mode() -> None:
    trace = redactor(FULL).redact_trace(build_job_trace(coverage_record()))
    assert trace is not None
    spans = _spans(trace)
    search = spans["qdrant_search"][0].attributes
    assert search["search_candidate_count"] == 27
    assert [item["rank"] for item in search["search_candidates"]] == [1, 2, 3]
    assert search["search_candidates"][0]["chunk_text"] == f"{ARABIC} candidate one"
    assert dict(search["search_candidates"][0]) | {"chunk_text": None} == {
        "rank": 1, "point_id": search["search_candidates"][0]["point_id"],
        "resource_id": search["search_candidates"][0]["resource_id"],
        "version_id": search["search_candidates"][0]["version_id"], "chunk_index": 41, "page": 12,
        "vector_score": 0.81, "sparse_score": 4.2, "fused_rank_score": 0.032, "chunk_text": None,
    }
    rerank = spans["rerank"][0].attributes["rerank_candidates"]
    assert [(item["decision"], item.get("drop_reason"), item["reranker_score"]) for item in rerank] == [
        ("kept", None, 3.1), ("dropped", "keep_limit", -2.0), ("kept", None, 1.5),
    ]
    assert rerank[0]["selected_rank"] == 1 and rerank[1]["rerank_rank"] == 3
    merges = spans["neighbor_lookup"][0].attributes["neighbor_merges"]
    assert [(item["selected_rank"], item["chunk_indexes"], item["merged_chunk_indexes"]) for item in merges] == [
        (1, (40, 41, 42), (40, 42)),
    ]


def test_identifiers_only_keeps_every_candidate_number_and_drops_every_candidate_text() -> None:
    trace = redactor().redact_trace(build_job_trace(coverage_record()))
    assert_no_student_bytes(trace)
    assert trace is not None
    search = _spans(trace)["qdrant_search"][0].attributes["search_candidates"]
    assert len(search) == 3 and all("chunk_text" not in item for item in search)
    assert search[1]["vector_score"] == 0.79 and search[1]["chunk_index"] == 7
    assert len(_spans(trace)["rerank"][0].attributes["rerank_candidates"]) == 3


def test_each_evidence_document_keeps_its_upload_link_and_chunk_index() -> None:
    record_value = coverage_record()
    for mode in (IDENTIFIERS_ONLY, FULL):
        trace = redactor(mode).redact_trace(build_job_trace(record_value))
        assert trace is not None
        evidence = sorted(_spans(trace)["evidence"], key=lambda span: span.attributes["selected_rank"])
        for span, row in zip(evidence, sorted(record_value.evidence, key=lambda item: item.selected_rank)):
            assert span.attributes["resource_id"] == str(row.resource_id)
            assert span.attributes["version_id"] == str(row.version_id)
            assert span.attributes["point_id"] == str(row.point_id)
        # The chunk index comes from the in-process candidate of the same point.
        assert [span.attributes["chunk_index"] for span in evidence] == [41, 42]


def test_candidates_whose_stage_was_not_observed_stay_on_the_retrieval_span() -> None:
    staged = coverage_record(stage_timings=(_stage("retrieval", 420, 950),))
    trace = redactor().redact_trace(build_job_trace(staged))
    assert trace is not None
    spans = _spans(trace)
    assert "qdrant_search" not in spans and "rerank" not in spans
    retrieval = spans["retrieval"][0].attributes
    assert retrieval["search_candidate_count"] == 27 and len(retrieval["rerank_candidates"]) == 3


def test_the_fact_buffer_keeps_candidates_requeues_and_the_message_time_bounded() -> None:
    clock = _Clock()
    buffer = JobTraceFactBuffer(clock=clock)
    job_id = uuid4()
    facts = _candidate_facts(record().evidence)
    buffer.record_retrieval_candidates(job_id, facts, keep_text=False)
    buffer.record_requeue(job_id, failure_kind=COLD_START_FAILURE_KIND, delay_seconds=2.5)
    buffer.record_requeue(job_id, failure_kind=COLD_START_FAILURE_KIND, delay_seconds=-1)  # refused
    buffer.record_requeue(job_id, failure_kind=None, delay_seconds=1)  # refused
    buffer.record_request_entry(job_id, message_created_at=datetime(2026, 10, 6, 8, 0))  # naive: refused
    buffer.record_request_entry(job_id, message_created_at=T0 - timedelta(seconds=3))
    buffer.record_retrieval_candidates(job_id, "not facts")  # ignored, never raises
    buffer.record_requeue("not-a-uuid", failure_kind="x", delay_seconds=1)
    merged = buffer.take(job_id).apply(record(job_id))
    assert merged.retrieval_candidates is not None
    assert all(item.chunk_text is None for item in merged.retrieval_candidates.search)
    assert merged.requeues == (RequeueFact(COLD_START_FAILURE_KIND, T0, T0 + timedelta(seconds=2.5)),)
    assert merged.message_created_at == T0 - timedelta(seconds=3)


def test_the_bounded_sink_keeps_candidate_text_only_in_full_mode() -> None:
    facts = _candidate_facts(record().evidence)
    for mode, kept in ((IDENTIFIERS_ONLY, False), (FULL, True)):
        bounded = sink(DictLoader({}), RecordingExporter(), mode=mode)
        job_id = uuid4()
        bounded.record_retrieval_candidates(job_id, facts)
        stored = bounded.facts.take(job_id).retrieval_candidates
        assert (stored.search[0].chunk_text is not None) is kept


def test_the_null_sink_accepts_the_new_facts_and_keeps_nothing() -> None:
    assert NULL_JOB_TRACE_SINK.record_retrieval_candidates(uuid4(), object()) is None
    assert NULL_JOB_TRACE_SINK.record_requeue(uuid4(), failure_kind="model_cold_start", delay_seconds=1) is None
    assert NULL_JOB_TRACE_SINK.record_request_entry(uuid4(), message_created_at=T0) is None


# -- ingestion -------------------------------------------------------------


def test_an_ingestion_queue_wait_and_ocr_span_are_built_from_the_record() -> None:
    item = ingestion_record(
        job_created_at=T0 - timedelta(seconds=40), job_available_at=T0 - timedelta(seconds=30), claimed_at=T0,
        ocr_page_count=4, ocr_started_at=T0 + timedelta(milliseconds=500), ocr_ended_at=T0 + timedelta(milliseconds=3_500),
        source_byte_size=1_234_567, source_page_count=40, upload_channel="admin_upload",
        course_ref="lms-course/cardiology", resource_title=FILE_NAME,
    )
    raw = build_ingestion_trace(item)
    names = [span.name for span in raw.spans]
    assert names[:4] == ["ingestion_job", "queue_wait", "extraction", "ocr"]
    root, queue, extraction, ocr = raw.spans[:4]
    assert root.start == queue.start == T0 - timedelta(seconds=30) and queue.end == T0
    assert queue.attributes["duration_ms"] == 30_000 and queue.attributes["job_age_ms"] == 40_000
    assert ocr.parent_span_id == extraction.span_id and ocr.attributes["ocr_page_count"] == 4
    assert ocr.attributes["duration_ms"] == 3_000
    plain = redactor().redact_trace(raw)
    assert_no_student_bytes(plain)
    assert plain is not None
    assert plain.root.attributes["source_byte_size"] == 1_234_567 and plain.root.attributes["source_page_count"] == 40
    assert plain.root.attributes["upload_channel"] == "admin_upload"
    assert "course_ref" not in plain.root.attributes and "resource_title" not in plain.root.attributes
    full = redactor(FULL).redact_trace(raw)
    assert full is not None and full.root.attributes["resource_title"] == FILE_NAME
    assert full.root.attributes["course_ref"] == "lms-course/cardiology"


def test_an_ingestion_without_queue_times_or_ocr_keeps_the_m81_tree() -> None:
    names = [span.name for span in build_ingestion_trace(ingestion_record()).spans]
    assert "queue_wait" not in names and "ocr" not in names


# -- plan P3 (2026-11-02): the v10 answer check ------------------------------

from scr.shared.answer_check import check_answer  # noqa: E402
from scr.trace_export import AnswerCheckFact  # noqa: E402


def _check():
    return check_answer(answer="## a\nx [S1]\n## b\ny", question="ما هو؟", plan=None, finish_reason="length")


def test_the_answer_check_becomes_a_counts_only_span_under_the_answer_run() -> None:
    base = record()
    answer_run = next(run for run in base.model_runs if run.invocation_kind == "answer")
    from dataclasses import replace

    traced = replace(base, answer_check=AnswerCheckFact(check=_check(), run_id=answer_run.run_id, checked_at=T0 + timedelta(seconds=3)))
    raw = build_job_trace(traced)
    (run_span,) = [span for span in raw.spans if span.name == "model_run" and span.attributes["run_id"] == answer_run.run_id]
    for mode in (IDENTIFIERS_ONLY, FULL):
        trace = redactor(mode).redact_trace(raw)
        assert trace is not None
        (span,) = _spans(trace)["answer_check"]
        assert span.parent_span_id == run_span.span_id
        assert span.attributes["answer_section_count"] == 2
        assert span.attributes["section_citation_counts"] == (1, 0)
        assert span.attributes["uncited_section_count"] == 1
        assert span.attributes["question_script"] == "arabic" and span.attributes["answer_script"] == "latin"
        assert span.attributes["script_matches"] is False and span.attributes["finish_reason"] == "length"
        assert "sections_match_plan" not in span.attributes, "no plan: no match is claimed"
    assert "answer_check" not in [span.name for span in build_job_trace(record()).spans]


def test_the_fact_buffer_and_the_sinks_keep_the_answer_check() -> None:
    clock = _Clock()
    buffer = JobTraceFactBuffer(clock=clock)
    job_id, run_id = uuid4(), uuid4()
    buffer.record_answer_check(job_id, "not a check", run_id=run_id)  # ignored, never raises
    buffer.record_answer_check("not-a-uuid", _check())
    buffer.record_answer_check(job_id, _check(), run_id=run_id)
    merged = buffer.take(job_id).apply(record(job_id))
    assert merged.answer_check == AnswerCheckFact(check=_check(), run_id=run_id, checked_at=T0)
    bounded = sink(DictLoader({}), RecordingExporter())
    bounded.record_answer_check(job_id, _check(), run_id=None)
    assert bounded.facts.take(job_id).answer_check.run_id is None
    assert NULL_JOB_TRACE_SINK.record_answer_check(job_id, _check(), run_id=run_id) is None


def test_a_rejected_answer_run_must_be_a_started_answer_and_at_most_two():
    """2026-11-08: the dispatcher rejects a degenerate answer run before its one regeneration."""
    from uuid import UUID as _UUID

    from scr.trace_export import JobTraceFactBuffer, ModelStartFact

    buffer = JobTraceFactBuffer()
    job = _UUID(int=501)
    token = buffer.verification_event(job, "claim", attempts=1, lease_fence=1)
    state = buffer._facts_for(job).verification
    for number in (1, 2, 3):
        buffer.verification_event(job, "plan", token=token, run_id=_UUID(int=number))
        buffer.verification_event(job, "start", token=token, fact=ModelStartFact(run_id=_UUID(int=number), kind="answer", prompt_snapshot_complete=True))
    buffer.verification_event(job, "reject", token=token, run_id=_UUID(int=1))
    buffer.verification_event(job, "reject", token=token, run_id=_UUID(int=2))
    assert state.rejected_answer_ids == [_UUID(int=1), _UUID(int=2)] and not state.loss_detected
    buffer.verification_event(job, "reject", token=token, run_id=_UUID(int=3))
    assert state.loss_detected

    other = _UUID(int=502)
    token = buffer.verification_event(other, "claim", attempts=1, lease_fence=1)
    buffer.verification_event(other, "reject", token=token, run_id=_UUID(int=9))
    assert buffer._facts_for(other).verification.loss_detected
