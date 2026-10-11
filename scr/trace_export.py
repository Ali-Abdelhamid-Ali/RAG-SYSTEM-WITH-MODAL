"""The trace exporter seam: recorded facts -> one tree per job -> redaction -> export.

What it is
----------
One answered question produces **one** trace whose root span is its
``rag_chat_jobs`` row.  Children are built only from facts the system already
records durably (plan rule ق-د: extend, do not build a second path):

* ``queue_wait``  -- ``accepted_at`` → ``first_pre_dispatch_at`` of the job;
* ``model_run``   -- one per ``model_runs`` row whose ``logical_request_id`` is
  the job id (tokens in/out, latency, model, prompt version, outcome);
* ``evidence``    -- one per ``retrieval_results`` row, under the model run it
  was selected for (resource/version UUIDs, rank, dense/sparse/RRF/rerank
  scores);
* ``feedback``    -- the student's rating, when one exists.

Per-stage durations (embedding, dense, sparse, RRF, rerank, prompt build) are
**not** stored anywhere durable today -- they exist only as log stage timings
-- so no node is invented for them.  See
``docs/implementation/p11-raw-business-events-proposal-20261006.md``.

The local database is the source of truth; an exporter is a mirror for viewing
(plan P11 "موضع الحقيقة").  A lost trace is acceptable; a delayed student
request is not.  So:

* :meth:`BoundedJobTraceSink.submit_job_completed` is a plain synchronous call
  that does one ``put_nowait`` and returns.  It cannot await, sleep, lock a
  database, or raise.  A full queue drops the newest submission and counts it.
* Loading, building, redacting and exporting happen in :meth:`drain_once`, on a
  background task, with the database read in a worker thread and the export
  bounded by a timeout.

Default: nothing
----------------
Tracing is off unless ``RAG_TRACE_EXPORT_ENABLED=true``.  While it is off,
:func:`job_trace_sink_from_environment` returns :data:`NULL_JOB_TRACE_SINK` and
calls neither factory, so **no exporter and no loader is ever constructed**.

No exporter backend ships yet
-----------------------------
``langsmith`` is present only *transitively* (``langchain-core==1.6.6``
requires ``langsmith>=0.3.45,<1.0.0``; the dev venv resolved ``0.14.4``) and is
pinned in no ``requirements-*.txt``.  Adding it is a dependency decision, and
the cloud-versus-self-hosted choice is a user decision (plan "القرار الوحيد
المطلوب").  So the production entry point passes no exporter factory, and
``RAG_TRACE_EXPORT_ENABLED=true`` refuses startup with a message saying so.
The :class:`TraceExporter` protocol is the whole contract a backend must meet,
and it can only ever be handed a :class:`~scr.trace_redaction.RedactedTrace`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
from queue import Empty, Full, Queue
import time
from typing import Protocol, runtime_checkable
from uuid import UUID

from scr.trace_redaction import (
    RawSpan,
    RawTrace,
    RedactedTrace,
    TraceConfigurationRefused,
    TraceExportSettings,
    TraceRedactor,
    trace_id_from_traceparent,
)

_EXPORT_TIMEOUT_SECONDS = 10.0
_POLL_SECONDS = 0.5


# ---------------------------------------------------------------------------
# Recorded facts.  A loader fills these from the tables that already exist;
# every field maps to a column named in its comment.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelRunFact:
    """One ``model_runs`` row (``scr/DB/models/model_run.py``)."""

    run_id: UUID
    invocation_kind: str
    outcome: str
    provider: str | None = None
    configured_model: str | None = None
    returned_model: str | None = None
    prompt_version: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    finish_reason: str | None = None
    failure_kind: str | None = None
    upstream_http_status: int | None = None
    usage_source: str | None = None
    # ``model_runs.prompt_messages`` -- exported only in ``full`` mode.
    prompt_messages: tuple[Mapping[str, str], ...] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class EvidenceFact:
    """One ``retrieval_results`` row (``scr/DB/models/retrieval_result.py``)."""

    model_run_id: UUID | None
    selected_rank: int
    resource_id: UUID | None = None
    version_id: UUID | None = None
    page: int | None = None
    library_scope: str | None = None
    vector_score: float | None = None
    sparse_score: float | None = None
    fused_rank_score: float | None = None
    reranker_score: float | None = None
    score_basis: str | None = None
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class FeedbackFact:
    """The ``message_feedback`` row for the delivered reply, if any."""

    feedback: str | None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class JobTraceRecord:
    """One ``rag_chat_jobs`` row plus its recorded children."""

    job_id: UUID
    kind: str
    state: str
    owner_user_id: str = field(repr=False)
    site: str = field(repr=False)
    channel_id: str = field(repr=False)
    question_message_id: str = field(repr=False)
    source_revision: int = 0
    traceparent: str | None = None
    accepted_at: datetime | None = None
    first_pre_dispatch_at: datetime | None = None
    generation_started_at: datetime | None = None
    completed_at: datetime | None = None
    attempts: int | None = None
    failure_kind: str | None = None
    # From ``rag_chat_jobs.answer_decision_json`` (``NativeAnswerDecision``).
    answer_outcome: str | None = None
    citation_status: str | None = None
    valid_citation_count: int | None = None
    unknown_citation_count: int | None = None
    source_count: int | None = None
    cited_sentence_count: int | None = None
    answer_sentence_count: int | None = None
    # ``rag_chat_jobs.question`` / ``answer_content`` -- ``full`` mode only.
    question_text: str | None = field(default=None, repr=False)
    answer_text: str | None = field(default=None, repr=False)
    model_runs: tuple[ModelRunFact, ...] = ()
    evidence: tuple[EvidenceFact, ...] = ()
    feedback: FeedbackFact | None = None


def _span_id(job_id: UUID, *parts: object) -> str:
    """Deterministic, so re-exporting one job yields the same span ids."""

    material = "\x1f".join(["p11-span-v1", str(job_id), *(str(part) for part in parts)])
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return digest if digest != "0" * 16 else "1" * 16


def _trace_id(record: JobTraceRecord) -> str:
    """The job's own W3C trace id when it has one, so OTel and traces join."""

    linked = trace_id_from_traceparent(record.traceparent)
    if linked is not None:
        return linked
    return hashlib.sha256(f"p11-trace-v1\x1f{record.job_id}".encode("utf-8")).hexdigest()[:32]


def build_job_trace(record: JobTraceRecord) -> RawTrace:
    """Assemble the unredacted tree for one job from recorded facts only."""

    root_id = _span_id(record.job_id, "job")
    spans: list[RawSpan] = [
        RawSpan(
            name="job",
            span_id=root_id,
            parent_span_id=None,
            start=record.accepted_at,
            end=record.completed_at,
            attributes={
                "job_id": record.job_id,
                "job_kind": record.kind,
                "job_state": record.state,
                "student_user_id": record.owner_user_id,
                "conversation_ref": (record.site, record.channel_id),
                "question_ref": (record.site, record.channel_id, record.question_message_id, record.source_revision),
                "source_revision": record.source_revision,
                "attempts": record.attempts,
                "job_failure_kind": record.failure_kind,
                "answer_outcome": record.answer_outcome,
                "refused": (
                    record.answer_outcome in {"no_context", "clarification"} if record.answer_outcome else None
                ),
                "citation_status": record.citation_status,
                "valid_citation_count": record.valid_citation_count,
                "unknown_citation_count": record.unknown_citation_count,
                "evidence_selected": record.source_count,
                "cited_sentence_count": record.cited_sentence_count,
                "answer_sentence_count": record.answer_sentence_count,
                "rated": record.feedback is not None and record.feedback.feedback is not None,
                "question_text": record.question_text,
                "answer_text": record.answer_text,
            },
        )
    ]
    if record.accepted_at is not None and record.first_pre_dispatch_at is not None:
        spans.append(
            RawSpan(
                name="queue_wait",
                span_id=_span_id(record.job_id, "queue_wait"),
                parent_span_id=root_id,
                start=record.accepted_at,
                end=record.first_pre_dispatch_at,
                attributes={"job_id": record.job_id},
            )
        )
    run_spans: dict[UUID, str] = {}
    for run in sorted(record.model_runs, key=lambda item: (item.started_at is None, item.started_at or datetime.min, str(item.run_id))):
        run_span = _span_id(record.job_id, "model_run", run.run_id)
        run_spans[run.run_id] = run_span
        spans.append(
            RawSpan(
                name="model_run",
                span_id=run_span,
                parent_span_id=root_id,
                start=run.started_at,
                end=run.completed_at,
                attributes={
                    "run_id": run.run_id,
                    "invocation_kind": run.invocation_kind,
                    "run_outcome": run.outcome,
                    "provider": run.provider,
                    "configured_model": run.configured_model,
                    "returned_model": run.returned_model,
                    "prompt_version": run.prompt_version,
                    "latency_ms": run.latency_ms,
                    "input_tokens": run.input_tokens,
                    "output_tokens": run.output_tokens,
                    "total_tokens": run.total_tokens,
                    "cached_tokens": run.cached_tokens,
                    "finish_reason": run.finish_reason,
                    "run_failure_kind": run.failure_kind,
                    "upstream_http_status": run.upstream_http_status,
                    "usage_source": run.usage_source,
                    "prompt_messages": run.prompt_messages,
                },
            )
        )
    for evidence in sorted(record.evidence, key=lambda item: (str(item.model_run_id), item.selected_rank)):
        parent = run_spans.get(evidence.model_run_id, root_id) if evidence.model_run_id is not None else root_id
        spans.append(
            RawSpan(
                name="evidence",
                span_id=_span_id(record.job_id, "evidence", evidence.model_run_id, evidence.selected_rank),
                parent_span_id=parent,
                start=evidence.recorded_at,
                end=evidence.recorded_at,
                attributes={
                    "model_run_id": evidence.model_run_id,
                    "selected_rank": evidence.selected_rank,
                    "resource_id": evidence.resource_id,
                    "version_id": evidence.version_id,
                    "page": evidence.page,
                    "library_scope": evidence.library_scope,
                    "vector_score": evidence.vector_score,
                    "sparse_score": evidence.sparse_score,
                    "fused_rank_score": evidence.fused_rank_score,
                    "reranker_score": evidence.reranker_score,
                    "score_basis": evidence.score_basis,
                },
            )
        )
    if record.feedback is not None:
        spans.append(
            RawSpan(
                name="feedback",
                span_id=_span_id(record.job_id, "feedback"),
                parent_span_id=root_id,
                start=record.feedback.updated_at,
                end=record.feedback.updated_at,
                attributes={"feedback": record.feedback.feedback},
            )
        )
    return RawTrace(trace_id=_trace_id(record), spans=tuple(spans))


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------


@runtime_checkable
class TraceExporter(Protocol):
    """A tracing backend.  It receives only what the redactor produced."""

    async def export(self, trace: RedactedTrace) -> None: ...


@runtime_checkable
class JobTraceLoader(Protocol):
    """Reads one job's recorded facts.  Called in a worker thread, never inline."""

    def load_job_trace(self, job_id: UUID) -> JobTraceRecord | None: ...


@runtime_checkable
class JobTraceSink(Protocol):
    """What the dispatcher calls at job completion.  Must never block or raise."""

    def submit_job_completed(self, job_id: UUID | str) -> bool: ...


class NullTraceExporter:
    """Accepts a redacted trace and does nothing with it."""

    async def export(self, trace: RedactedTrace) -> None:
        return None


class NullJobTraceSink:
    """The default sink: tracing is disabled, nothing is queued or built."""

    def submit_job_completed(self, job_id: UUID | str) -> bool:
        return False


NULL_JOB_TRACE_SINK = NullJobTraceSink()


def _job_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except (ValueError, AttributeError):
            return None
    return None


@dataclass
class TraceSinkCounters:
    """In-process counters for one sink.  Never persisted (plan rule ق-أ)."""

    submitted: int = 0
    dropped_full: int = 0
    dropped_invalid: int = 0
    dropped_stale: int = 0
    not_found: int = 0
    exported: int = 0
    failed: int = 0


class BoundedJobTraceSink:
    """A bounded, drop-when-full queue in front of a loader and an exporter."""

    def __init__(
        self,
        *,
        loader: JobTraceLoader,
        exporter: TraceExporter,
        redactor: TraceRedactor,
        capacity: int,
        max_age_seconds: float,
        export_timeout_seconds: float = _EXPORT_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
            raise ValueError("trace queue capacity must be a positive integer")
        self._loader = loader
        self._exporter = exporter
        self._redactor = redactor
        self._capacity = capacity
        self._max_age_seconds = float(max_age_seconds)
        self._export_timeout_seconds = float(export_timeout_seconds)
        self._clock = clock
        # ``queue.Queue`` so a submission from any thread is safe; only
        # ``put_nowait`` / ``get_nowait`` are ever used, so nothing waits on it.
        self._queue: Queue[tuple[UUID, float]] = Queue(maxsize=capacity)
        self.counters = TraceSinkCounters()

    @property
    def capacity(self) -> int:
        return self._capacity

    def pending(self) -> int:
        return self._queue.qsize()

    def submit_job_completed(self, job_id: UUID | str) -> bool:
        """Queue one completed job.  ``False`` means it was dropped.  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None:
                self.counters.dropped_invalid += 1
                return False
            self._queue.put_nowait((parsed, self._clock()))
        except Full:
            self.counters.dropped_full += 1
            return False
        except Exception:
            self.counters.dropped_invalid += 1
            return False
        self.counters.submitted += 1
        return True

    async def drain_once(self) -> int:
        """Process what is queued now (at most ``capacity`` items).  Never raises."""

        processed = 0
        for _ in range(self._capacity):
            try:
                job_id, enqueued_at = self._queue.get_nowait()
            except Empty:
                break
            processed += 1
            try:
                await self._process(job_id, enqueued_at)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.counters.failed += 1
        return processed

    async def _process(self, job_id: UUID, enqueued_at: float) -> None:
        if self._clock() - enqueued_at > self._max_age_seconds:
            self.counters.dropped_stale += 1
            return
        record = await asyncio.to_thread(self._loader.load_job_trace, job_id)
        if record is None:
            self.counters.not_found += 1
            return
        redacted = self._redactor.redact_trace(build_job_trace(record))
        if redacted is None:
            self.counters.failed += 1
            return
        await asyncio.wait_for(self._exporter.export(redacted), timeout=self._export_timeout_seconds)
        self.counters.exported += 1

    async def run(self, stop: asyncio.Event, *, poll_seconds: float = _POLL_SECONDS) -> None:
        """Drain until ``stop`` is set.  Polls; never holds a request open."""

        while not stop.is_set():
            if await self.drain_once():
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)


@asynccontextmanager
async def running_job_trace_sink(sink: JobTraceSink) -> AsyncIterator[JobTraceSink]:
    """Run a bounded sink's drain loop for the duration of the block.

    The null sink starts nothing.  Shutdown is bounded: the loop is stopped and
    cancelled, and whatever is still queued is dropped, never awaited.
    """

    if not isinstance(sink, BoundedJobTraceSink):
        yield sink
        return
    stop = asyncio.Event()
    task = asyncio.create_task(sink.run(stop), name="p11-trace-export")
    try:
        yield sink
    finally:
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


def job_trace_sink_from_environment(
    *,
    loader_factory: Callable[[], JobTraceLoader] | None,
    exporter_factory: Callable[[TraceExportSettings], TraceExporter] | None,
    environ: Mapping[str, str] | None = None,
) -> JobTraceSink:
    """Compose the job-trace sink at a process entry point, or refuse to start.

    Disabled (the default): return :data:`NULL_JOB_TRACE_SINK` and call neither
    factory.  Enabled: both factories are required.
    """

    settings = TraceExportSettings.from_environment(environ)
    if not settings.enabled:
        return NULL_JOB_TRACE_SINK
    if exporter_factory is None:
        raise TraceConfigurationRefused(
            "RAG_TRACE_EXPORT_ENABLED=true but this build ships no approved trace exporter backend; "
            "the LangSmith dependency and the cloud/self-hosted choice are pending decisions"
        )
    if loader_factory is None:
        raise TraceConfigurationRefused(
            "RAG_TRACE_EXPORT_ENABLED=true but no job-trace loader is composed for this process"
        )
    return BoundedJobTraceSink(
        loader=loader_factory(),
        exporter=exporter_factory(settings),
        redactor=TraceRedactor.from_settings(settings),
        capacity=settings.queue_capacity,
        max_age_seconds=settings.max_age_seconds,
    )


__all__ = [
    "BoundedJobTraceSink",
    "EvidenceFact",
    "FeedbackFact",
    "JobTraceLoader",
    "JobTraceRecord",
    "JobTraceSink",
    "ModelRunFact",
    "NULL_JOB_TRACE_SINK",
    "NullJobTraceSink",
    "NullTraceExporter",
    "TraceExporter",
    "TraceSinkCounters",
    "build_job_trace",
    "job_trace_sink_from_environment",
    "running_job_trace_sink",
]

