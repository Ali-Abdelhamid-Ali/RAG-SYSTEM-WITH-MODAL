"""The trace exporter seam: recorded facts -> one tree per job -> redaction -> export.

What it is
----------
One answered question produces **one** trace whose root span is its
``rag_chat_jobs`` row.  Children come from the product tables and from facts
captured in process:

* ``queue_wait``  -- ``accepted_at`` → ``first_pre_dispatch_at`` of the job;
* ``model_run``   -- one per model call filed under the job id (tokens in/out,
  latency, model, request parameters, prompt version, outcome, and the exact
  prompt in ``full`` mode).  Since M8.2 (2026-10-12) these are **captured in
  process** by ``scr.integrations.model_telemetry.TraceModelRunRecorder`` at
  the call: the ``model_runs`` table was dropped by the owner's decision
  ("نشيل جداول التسجيل البحت بس"), so LangSmith is the only record of a run;
* ``evidence``    -- one per ``retrieval_results`` row of the job's question
  (resource/version UUIDs, rank, dense/sparse/RRF/rerank scores, ``cited``);
* ``feedback``    -- the student's rating, when one exists.

Per-stage durations (embedding, Qdrant search, rerank, retrieval, delivery)
are **not** stored anywhere durable -- they exist only as the safe
``stage_end``/``stage_failure`` metric events.  M8.1 (2026-10-12) taps those
events in the same process (:class:`JobTraceFactBuffer`, registered on
``scr.operational_metrics`` only while a bounded sink runs) and adds the
stage spans ``retrieval`` (with ``embedding``, ``qdrant_search``, ``rerank``,
``neighbor_lookup`` beneath it), ``prompt_build`` and ``delivery``.  A stage
the process did not observe (another worker, a restart) is simply absent: no
node is invented.  The search query and rewrite text are captured the same
way, because neither is stored.  The job, its retrieval rows, the chunk text
and the rating come from the database; the model runs, stage timings and
queries come from the process.  Nothing here writes.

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

The exporter backend (M8.1, 2026-10-12)
--------------------------------------
``scr/trace_langsmith.py`` is the one backend: the LangSmith SDK, pinned in
``requirements-api.txt``.  The composition root passes it, with the database
loader, to the dispatcher; the library worker composes it for ingestion
traces (:class:`BoundedIngestionTraceSink`).  A process that is handed no
exporter or no loader still refuses ``RAG_TRACE_EXPORT_ENABLED=true``.  The
:class:`TraceExporter` protocol is the whole contract a backend must meet, and
it can only ever be handed a :class:`~scr.trace_redaction.RedactedTrace`.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import hashlib
from queue import Empty, Full, Queue
import threading
import time
from typing import Protocol, runtime_checkable
from uuid import UUID, uuid4

from scr.operational_metrics import add_safe_event_observer, remove_safe_event_observer
from scr.shared.answer_check import AnswerCheck
from scr.trace_redaction import (
    LMS_PAGE_SKIP_REASONS,
    LMS_SYNC_FAILURE_CODES,
    PromptContextCapture,
    RawSpan,
    RawTrace,
    RedactedTrace,
    TraceConfigurationRefused,
    TraceExportSettings,
    TraceRedactor,
    text_expectation,
    trace_id_from_traceparent,
)

_EXPORT_TIMEOUT_SECONDS = 10.0
_POLL_SECONDS = 0.5


# ---------------------------------------------------------------------------
# Recorded facts.  A loader fills these from the tables that already exist;
# every field maps to a column named in its comment.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class ModelStartFact:
    run_id: UUID
    kind: str
    prompt_snapshot_complete: bool
    # Produced as immutable text-free summaries, never live prompt/source data.
    prompt: tuple | None = field(default=None, repr=False)
    context: object | None = field(default=None, repr=False)


@dataclass(repr=False)
class VerificationLifecycle:
    """One bounded in-memory generation lifecycle; never durable evidence."""

    token: UUID = field(default_factory=uuid4, repr=False)
    lifecycle_started: bool = False
    loss_detected: bool = False
    last_attempt: int | None = None
    lease_fence: int | None = None
    requeued: bool = False
    starts: list[ModelStartFact] = field(default_factory=list, repr=False)
    expected_final_invocation_id: UUID | None = None
    final_binding_id: UUID | None = None
    no_answer_reason: str | None = None
    #: Answer runs the dispatcher rejected as degenerate and regenerated once
    #: (2026-11-08); a rejected run is a legitimate non-final answer run.
    rejected_answer_ids: list[UUID] = field(default_factory=list, repr=False)

    def claim(self, *, attempts, lease_fence):
        valid = type(attempts) is int and 1 <= attempts <= 2**31 - 1
        valid = valid and type(lease_fence) is int and 1 <= lease_fence <= 2**63 - 1
        if not valid:
            self.loss_detected = True
            return None
        if self.last_attempt is None:
            self.lifecycle_started = attempts == 1
            self.loss_detected |= not self.lifecycle_started
        elif not (self.requeued and attempts == self.last_attempt + 1
                  and lease_fence > self.lease_fence and self.final_binding_id is None
                  and self.no_answer_reason is None):
            self.loss_detected = True
        self.last_attempt, self.lease_fence = attempts, lease_fence
        self.requeued = False
        return self.token

    def current_token(self, lease_fence):
        if type(lease_fence) is not int or lease_fence != self.lease_fence:
            self.loss_detected = True
            return None
        return self.token if self.lifecycle_started else None

    def requeue(self, lease_fence):
        if type(lease_fence) is not int or lease_fence != self.lease_fence or self.requeued:
            self.loss_detected = True
            return
        self.requeued = True

    def _accept(self, token):
        if type(token) is not UUID or token != self.token or not self.lifecycle_started:
            self.loss_detected = True
            return False
        return True

    def plan_answer(self, token, run_id):
        if not self._accept(token):
            return
        if type(run_id) is not UUID or self.final_binding_id is not None or self.no_answer_reason is not None:
            self.loss_detected = True
            return
        self.expected_final_invocation_id = run_id

    def start(self, token, fact):
        if not self._accept(token):
            return
        if type(fact) is not ModelStartFact or type(fact.run_id) is not UUID or fact.kind not in {
            "answer", "answer_plan", "query_rewrite", "title", "summary"
        } or len(self.starts) >= 16 or any(item.run_id == fact.run_id for item in self.starts):
            self.loss_detected = True
            return
        if fact.kind == "answer" and fact.run_id != self.expected_final_invocation_id:
            self.loss_detected = True
        self.starts.append(fact)

    def bind(self, token, run_id):
        if not self._accept(token):
            return
        if type(run_id) is not UUID or run_id != self.expected_final_invocation_id or self.final_binding_id is not None:
            self.loss_detected = True
            return
        self.final_binding_id = run_id

    def reject_answer(self, token, run_id):
        """Record that a started answer run was rejected as degenerate (at most 2)."""
        if not self._accept(token):
            return
        started = any(item.run_id == run_id and item.kind == "answer" for item in self.starts)
        if type(run_id) is not UUID or not started or run_id in self.rejected_answer_ids \
                or self.final_binding_id is not None or len(self.rejected_answer_ids) >= 2:
            self.loss_detected = True
            return
        self.rejected_answer_ids.append(run_id)

    def no_answer(self, token, reason):
        if not self._accept(token):
            return
        if reason not in {"clarification", "course_choice"} or self.no_answer_reason is not None \
                or self.expected_final_invocation_id is not None or self.final_binding_id is not None:
            self.loss_detected = True
            return
        self.no_answer_reason = reason

    def expectation(self, *, question, final_answer, completions, digest):
        """Return counts/hashes only; actual outbound comparison happens later."""
        return {
            "lifecycle_started": self.lifecycle_started,
            "loss_detected": self.loss_detected,
            "expected_final_invocation_id": str(self.expected_final_invocation_id) if self.expected_final_invocation_id else None,
            "final_binding_id": str(self.final_binding_id) if self.final_binding_id else None,
            "no_answer_reason": self.no_answer_reason,
            "rejected_answer_ids": [str(run_id) for run_id in self.rejected_answer_ids],
            "question": digest(question) if type(question) is str else None,
            "final_answer": digest(final_answer) if type(final_answer) is str else None,
            "starts": [{"run_id": str(fact.run_id), "kind": fact.kind,
                "prompt_snapshot_complete": fact.prompt_snapshot_complete,
                "prompt": fact.prompt, "context": fact.context} for fact in self.starts],
            "completions": [{"run_id": str(fact.run_id), "kind": fact.invocation_kind, "outcome": fact.outcome,
                "raw_completion": digest(fact.raw_completion) if type(fact.raw_completion) is str else None}
                for fact in completions],
        }


@dataclass(frozen=True)
class StageTimingFact:
    """One stage the process observed for a job (a safe ``stage_end`` event).

    ``stage`` is already a trace span name (``retrieval``, ``embedding``,
    ``qdrant_search``, ``rerank``, ``neighbor_lookup``, ``delivery`` for an
    answer; ``extraction``, ``embeddings``, ``qdrant_upsert``, ``publish`` for
    an ingestion).  Times are UTC wall clock.
    """

    stage: str
    started_at: datetime
    ended_at: datetime
    outcome: str = "success"


@dataclass(frozen=True)
class ModelRunFact:
    """One model call, captured in process at the call (M8.2).

    The fields are those the dropped ``model_runs`` table held, plus the
    request parameters; ``scr/integrations/model_telemetry.py`` builds it.
    """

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
    max_tokens: int | None = None
    temperature: float | None = None
    #: The study-answer floor sent (plan 2026-11-08 A1), else ``None``.
    min_tokens: int | None = None
    has_image: bool | None = None
    # The exact rendered prompt -- exported only in ``full`` mode.
    prompt_messages: tuple[Mapping[str, str], ...] | None = field(default=None, repr=False)
    raw_completion: str | None = field(default=None, repr=False)
    prompt_context: PromptContextCapture | None = field(default=None, repr=False)
    prompt_snapshot_complete: bool = False


@dataclass(frozen=True)
class EvidenceFact:
    """One ``retrieval_results`` row (``scr/DB/models/retrieval_result.py``).

    ``model_run_id`` is always ``None`` since M8.2: the column and the table
    it referenced were dropped.  ``retrieval_request_id`` groups the rows of
    one generation attempt.
    """

    model_run_id: UUID | None
    selected_rank: int
    retrieval_request_id: UUID | None = None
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
    # M8.1 -- ``retrieval_results.cited`` and the chunk the row points at.
    cited: bool | None = None
    chunk_index: int | None = None
    pages: tuple[int, ...] | None = None
    # The exact chunk text from ``rag_library_versions.extraction_manifest``,
    # the resource title and the version's file name -- ``full`` mode only.
    chunk_text: str | None = field(default=None, repr=False)
    text_origin: str | None = None
    source_title: str | None = field(default=None, repr=False)
    source_name: str | None = field(default=None, repr=False)
    #: ``retrieval_results.chunk_id``: the Qdrant point the row cites.  It
    #: links the row to its search/rerank candidate and, when the manifest
    #: text was not read, supplies its ``chunk_index``.
    point_id: UUID | None = None


@dataclass(frozen=True)
class SearchCandidateFact:
    """One hit the library search returned, before rerank (in process).

    ``rank`` is its 1-based position in the search result.  Scores are the
    raw values the search returned: dense cosine, sparse score and RRF.
    """

    rank: int
    point_id: UUID | None = None
    resource_id: UUID | None = None
    version_id: UUID | None = None
    chunk_index: int | None = None
    page: int | None = None
    pages: tuple[int, ...] | None = None
    vector_score: float | None = None
    sparse_score: float | None = None
    fused_rank_score: float | None = None
    chunk_text: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RerankCandidateFact:
    """What the reranker and source selection did with one candidate.

    ``decision`` is ``kept`` when the candidate became a prompt source
    (``selected_rank`` is its ``S`` number) and ``dropped`` otherwise, with
    ``drop_reason`` one of ``keep_limit`` (below the rerank keep count),
    ``threshold`` (a relevance/score floor), ``duplicate`` (the same chunk
    ranked higher) or ``other`` (the source count or context budget).
    """

    rank: int
    decision: str
    rerank_rank: int | None = None
    point_id: UUID | None = None
    resource_id: UUID | None = None
    version_id: UUID | None = None
    chunk_index: int | None = None
    page: int | None = None
    reranker_score: float | None = None
    reranker_relevance: float | None = None
    drop_reason: str | None = None
    selected_rank: int | None = None


@dataclass(frozen=True)
class NeighborMergeFact:
    """The chunks merged into one selected source (M13 T18 small-to-big)."""

    selected_rank: int
    seed_chunk_index: int
    chunk_indexes: tuple[int, ...]
    point_id: UUID | None = None
    resource_id: UUID | None = None
    version_id: UUID | None = None

    @property
    def merged_chunk_indexes(self) -> tuple[int, ...]:
        return tuple(index for index in self.chunk_indexes if index != self.seed_chunk_index)


@dataclass(frozen=True)
class RetrievalTraceFacts:
    """One retrieval's candidates before and after rerank (tracing coverage).

    Built by the retrieval service from values it already holds, never by a
    second search; it changes no ranking.  ``search_candidate_count`` is the
    full number of hits, ``search`` at most the rerank window.
    """

    search_candidate_count: int
    search: tuple[SearchCandidateFact, ...] = ()
    rerank: tuple[RerankCandidateFact, ...] = ()
    neighbors: tuple[NeighborMergeFact, ...] = ()

    def without_text(self) -> "RetrievalTraceFacts":
        return replace(self, search=tuple(replace(item, chunk_text=None) for item in self.search))


@dataclass(frozen=True)
class RequeueFact:
    """One pre-dispatch requeue of an answer job, observed in process.

    ``failure_kind`` is the durable kind the requeue wrote (for example
    ``model_cold_start``); ``available_at`` is when the job became claimable
    again.
    """

    failure_kind: str
    requeued_at: datetime
    available_at: datetime


@dataclass(frozen=True)
class AnswerCheckFact:
    """The v10 answer check of one answer run (plan P3), observed in process."""

    check: AnswerCheck
    run_id: UUID | None
    checked_at: datetime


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
    identity_epoch: str | None = field(default=None, repr=False)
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
    response_kind: str | None = None
    service_grounding_outcome: str | None = None
    #: Why the first answer was regenerated once (2026-11-08), else ``None``.
    regeneration_reason: str | None = None
    #: Plan 2026-11-08 A3/A6: the incomplete flag and the citation-support record.
    answer_incomplete: bool | None = None
    citation_support_status: str | None = None
    citation_supported_count: int | None = None
    citation_low_support_count: int | None = None
    #: Plan 2026-11-08 A8: how an English draft ended, else ``None``.
    pivot_status: str | None = None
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
    # M8.1.  ``query_rewrite_status`` is ``answer_decision_json.query_status``;
    # the two texts and the stage timings are captured in process (they are
    # stored nowhere) -- ``full`` mode carries the texts.
    query_rewrite_status: str | None = None
    search_query: str | None = field(default=None, repr=False)
    rewritten_query: str | None = field(default=None, repr=False)
    stage_timings: tuple[StageTimingFact, ...] = ()
    verification_expectation: Mapping[str, object] | None = field(default=None, repr=False)
    # Tracing coverage (2026-11-01).  ``request_channel`` is derived from the
    # stored channel id; ``message_created_at`` is the student's message time
    # the dispatcher proved from its source (Raven creation or mobile ask
    # time); the retrieval candidates and the requeues are captured in process.
    request_channel: str | None = None
    message_created_at: datetime | None = None
    retrieval_candidates: RetrievalTraceFacts | None = field(default=None, repr=False)
    requeues: tuple[RequeueFact, ...] = ()
    # Plan P3 (2026-11-02): the v10 answer check, captured in process.
    answer_check: AnswerCheckFact | None = None


def _span_id(job_id: UUID, *parts: object) -> str:
    """Deterministic, so re-exporting one job yields the same span ids."""

    material = "\x1f".join(["p11-span-v1", str(job_id), *(str(part) for part in parts)])
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return digest if digest != "0" * 16 else "1" * 16


def _trace_id(record: JobTraceRecord) -> str:
    """The job's own W3C trace id when it has one, so OTel and traces join."""

    return job_root_span_identity(record.job_id, record.traceparent)[0]


def job_root_span_identity(job_id: UUID, traceparent: str | None) -> tuple[str, str]:
    """The exact existing durable root identity; independent of lost text facts."""
    linked = trace_id_from_traceparent(traceparent)
    trace_id = linked if linked is not None else hashlib.sha256(
        f"p11-trace-v1\x1f{job_id}".encode("utf-8")).hexdigest()[:32]
    return trace_id, _span_id(job_id, "job")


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
                "response_kind": record.response_kind,
                "service_grounding_outcome": record.service_grounding_outcome,
                "regeneration_reason": record.regeneration_reason,
                "answer_incomplete": record.answer_incomplete,
                "citation_support_status": record.citation_support_status,
                "citation_supported_count": record.citation_supported_count,
                "citation_low_support_count": record.citation_low_support_count,
                "pivot_status": record.pivot_status,
                "valid_citation_count": record.valid_citation_count,
                "unknown_citation_count": record.unknown_citation_count,
                "evidence_selected": record.source_count,
                "cited_sentence_count": record.cited_sentence_count,
                "answer_sentence_count": record.answer_sentence_count,
                "rated": record.feedback is not None and record.feedback.feedback is not None,
                "query_rewrite_status": record.query_rewrite_status,
                "question_text": record.question_text,
                "answer_text": record.answer_text,
                "verification_expectation": record.verification_expectation,
                "search_query": record.search_query,
                "rewritten_query": record.rewritten_query,
                **_request_entry_attributes(record),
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
    cold_wait = _cold_start_wait_span(record, parent=root_id)
    if cold_wait is not None:
        spans.append(cold_wait)
    stages = _last_stage_by_name(record.stage_timings)
    retrieval_span: str | None = None
    retrieval = stages.get("retrieval")
    candidates = _candidate_attributes(record.retrieval_candidates)
    if retrieval is not None:
        retrieval_span = _span_id(record.job_id, "retrieval")
        unplaced = {
            key: value for key, value in candidates.items()
            if _CANDIDATE_STAGE[key] not in stages
        }
        spans.append(_stage_span(record.job_id, retrieval, parent=root_id, span_id=retrieval_span, extra={
            "search_query": record.search_query,
            "query_rewrite_status": record.query_rewrite_status,
            # A candidate list whose own stage was not observed stays on the
            # retrieval span rather than inventing a stage node for it.
            **unplaced,
        }))
    for name in ("embedding", "qdrant_search", "rerank", "neighbor_lookup"):
        stage = stages.get(name)
        if stage is not None:
            spans.append(_stage_span(
                record.job_id, stage, parent=retrieval_span or root_id, span_id=_span_id(record.job_id, name),
                extra={key: value for key, value in candidates.items() if _CANDIDATE_STAGE[key] == name},
            ))
    chunk_by_point = _chunk_index_by_point(record.retrieval_candidates)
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
                    "max_tokens": run.max_tokens,
                    "temperature": run.temperature,
                    "min_tokens": run.min_tokens,
                    "has_image": run.has_image,
                    "prompt_messages": run.prompt_messages,
                    "prompt_context": run.prompt_context,
                    "prompt_snapshot_complete": run.prompt_snapshot_complete,
                    "raw_completion": run.raw_completion,
                },
            )
        )
    answer_run = _answer_run(record.model_runs)
    if answer_run is not None and answer_run.started_at is not None:
        prompt_start = answer_run.started_at
        if retrieval is not None and _not_after(retrieval.ended_at, answer_run.started_at):
            prompt_start = retrieval.ended_at
        spans.append(RawSpan(
            name="prompt_build",
            span_id=_span_id(record.job_id, "prompt_build"),
            parent_span_id=root_id,
            start=prompt_start,
            end=answer_run.started_at,
            attributes={
                "prompt_version": answer_run.prompt_version,
                "prompt_message_count": len(answer_run.prompt_messages) if answer_run.prompt_messages else None,
                "prompt_messages": answer_run.prompt_messages,
            },
        ))
    for evidence in sorted(record.evidence, key=lambda item: (str(item.retrieval_request_id or item.model_run_id), item.selected_rank)):
        if retrieval_span is not None:
            parent = retrieval_span
        else:
            parent = run_spans.get(evidence.model_run_id, root_id) if evidence.model_run_id is not None else root_id
        spans.append(
            RawSpan(
                name="evidence",
                span_id=_span_id(
                    record.job_id, "evidence", evidence.retrieval_request_id or evidence.model_run_id,
                    evidence.selected_rank,
                ),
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
                    "cited": evidence.cited,
                    "chunk_index": (
                        evidence.chunk_index if evidence.chunk_index is not None
                        else chunk_by_point.get(evidence.point_id)
                    ),
                    "point_id": evidence.point_id,
                    "pages": evidence.pages,
                    "text_origin": evidence.text_origin,
                    "chunk_text": evidence.chunk_text,
                    "chunk_characters": len(evidence.chunk_text) if evidence.chunk_text is not None else None,
                    "source_title": evidence.source_title,
                    "source_name": evidence.source_name,
                },
            )
        )
    if isinstance(record.answer_check, AnswerCheckFact):
        check = record.answer_check
        spans.append(RawSpan(
            name="answer_check",
            span_id=_span_id(record.job_id, "answer_check"),
            parent_span_id=run_spans.get(check.run_id, root_id) if check.run_id is not None else root_id,
            start=check.checked_at,
            end=check.checked_at,
            attributes={**check.check.attributes(), "section_citation_counts": check.check.section_citation_counts},
        ))
    delivery = stages.get("delivery")
    if delivery is not None:
        spans.append(_stage_span(record.job_id, delivery, parent=root_id, span_id=_span_id(record.job_id, "delivery")))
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


#: ``scr.DB.crud.jobs.MODEL_COLD_START_FAILURE_KIND`` and
#: ``MODEL_CAPACITY_FAILURE_KIND``, read by value: platform may not import
#: ``answering`` (pinned equal by the mirror test).
COLD_START_FAILURE_KIND = "model_cold_start"
CAPACITY_FAILURE_KIND = "model_capacity"
MODEL_WAIT_FAILURE_KINDS = frozenset({COLD_START_FAILURE_KIND, CAPACITY_FAILURE_KIND})
#: B9 (release 2026-11-08): ``scr.DB.schemas.pending_files`` kinds, by value
#: (pinned equal by the mirror test).  ``file_staging`` is a queue wait for a
#: file sent with the question -- not a model wait, so it never counts toward
#: ``model_cold_start_wait`` -- and ``file_staging_failed`` its terminal end.
FILE_STAGING_FAILURE_KIND = "file_staging"
FILE_STAGING_FAILED_FAILURE_KIND = "file_staging_failed"
QUEUE_WAIT_FAILURE_KINDS = MODEL_WAIT_FAILURE_KINDS | {FILE_STAGING_FAILURE_KIND}
#: Which stage span carries each candidate attribute.
_CANDIDATE_STAGE: Mapping[str, str] = {
    "search_candidate_count": "qdrant_search",
    "search_candidates": "qdrant_search",
    "rerank_candidates": "rerank",
    "neighbor_merges": "neighbor_lookup",
}


def _milliseconds(start: datetime | None, end: datetime | None) -> int | None:
    """``end - start`` in whole milliseconds, or ``None`` (missing, mixed zones, negative)."""

    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return None
    try:
        value = int((end - start).total_seconds() * 1000)
    except TypeError:
        return None
    return value if value >= 0 else None


def _request_entry_attributes(record: JobTraceRecord) -> dict[str, object]:
    """Where and when the student asked, and the wait before generation.

    ``pre_generation_wait_ms`` runs from the first acceptance to the start of
    generation, both durable, so a cold start that requeued the job is inside
    it whichever process claimed it last.
    """

    attempts = record.attempts if isinstance(record.attempts, int) and not isinstance(record.attempts, bool) else None
    return {
        "request_channel": record.request_channel,
        "message_created_at": record.message_created_at,
        "job_accepted_at": record.accepted_at,
        "message_to_accept_ms": _milliseconds(record.message_created_at, record.accepted_at),
        "message_to_complete_ms": _milliseconds(record.message_created_at, record.completed_at),
        "pre_generation_wait_ms": _milliseconds(record.accepted_at, record.generation_started_at),
        "reschedule_count": attempts - 1 if attempts is not None and attempts >= 1 else None,
    }


def _cold_start_wait_span(record: JobTraceRecord, *, parent: str) -> RawSpan | None:
    """The time an answer spent in the queue waiting for the model, or ``None``.

    The durable answer queue (2026-11-01) waits for a cold model
    (``model_cold_start``) and for a busy one (``model_capacity``); both are
    this one span, with a count of each.  It starts at the first such requeue
    and ends when generation started (durable) or, without it, when the last
    such requeue made the job claimable again.  The requeues are observed in
    process.
    """

    cold = sorted(
        (item for item in record.requeues if isinstance(item, RequeueFact) and item.failure_kind in MODEL_WAIT_FAILURE_KINDS),
        key=lambda item: item.requeued_at,
    )
    if not cold:
        return None
    start = cold[0].requeued_at
    end = cold[-1].available_at
    generation = record.generation_started_at
    if isinstance(generation, datetime) and _not_after(cold[-1].requeued_at, generation):
        end = generation
    waited = _milliseconds(start, end)
    return RawSpan(
        name="model_cold_start_wait",
        span_id=_span_id(record.job_id, "model_cold_start_wait"),
        parent_span_id=parent,
        start=start,
        end=end if waited is not None else start,
        attributes={
            "job_id": record.job_id,
            "duration_ms": waited,
            "cold_start_wait_ms": waited,
            "cold_start_reschedules": sum(1 for item in cold if item.failure_kind == COLD_START_FAILURE_KIND),
            "capacity_reschedules": sum(1 for item in cold if item.failure_kind == CAPACITY_FAILURE_KIND),
        },
    )


def _candidate_attributes(facts: RetrievalTraceFacts | None) -> dict[str, object]:
    """Flat records for the redactor's ``records:`` kinds; empty when not captured."""

    if not isinstance(facts, RetrievalTraceFacts):
        return {}
    result: dict[str, object] = {"search_candidate_count": facts.search_candidate_count}
    if facts.search:
        result["search_candidates"] = tuple({
            "rank": item.rank, "point_id": item.point_id, "resource_id": item.resource_id,
            "version_id": item.version_id, "chunk_index": item.chunk_index, "page": item.page,
            "pages": item.pages, "vector_score": item.vector_score, "sparse_score": item.sparse_score,
            "fused_rank_score": item.fused_rank_score, "chunk_text": item.chunk_text,
        } for item in facts.search)
    if facts.rerank:
        result["rerank_candidates"] = tuple({
            "rank": item.rank, "rerank_rank": item.rerank_rank, "point_id": item.point_id,
            "resource_id": item.resource_id, "version_id": item.version_id, "chunk_index": item.chunk_index,
            "page": item.page, "reranker_score": item.reranker_score, "reranker_relevance": item.reranker_relevance,
            "decision": item.decision, "drop_reason": item.drop_reason, "selected_rank": item.selected_rank,
        } for item in facts.rerank)
    if facts.neighbors:
        result["neighbor_merges"] = tuple({
            "selected_rank": item.selected_rank, "point_id": item.point_id, "resource_id": item.resource_id,
            "version_id": item.version_id, "seed_chunk_index": item.seed_chunk_index,
            "chunk_indexes": item.chunk_indexes, "merged_chunk_indexes": item.merged_chunk_indexes,
        } for item in facts.neighbors)
    return result


def _chunk_index_by_point(facts: RetrievalTraceFacts | None) -> dict[UUID, int]:
    if not isinstance(facts, RetrievalTraceFacts):
        return {}
    found: dict[UUID, int] = {}
    for item in (*facts.search, *facts.rerank):
        if item.point_id is not None and isinstance(item.chunk_index, int):
            found.setdefault(item.point_id, item.chunk_index)
    for merge in facts.neighbors:
        if merge.point_id is not None:
            found.setdefault(merge.point_id, merge.seed_chunk_index)
    return found


def _not_after(first: datetime, second: datetime) -> bool:
    """``first <= second``; ``False`` when one is naive and the other aware."""

    try:
        return first <= second
    except TypeError:
        return False


def _answer_run(runs: tuple[ModelRunFact, ...]) -> ModelRunFact | None:
    answers = [run for run in runs if run.invocation_kind == "answer"]
    if not answers:
        return None
    return max(answers, key=lambda item: (item.started_at is not None, item.started_at or datetime.min.replace(tzinfo=UTC)))


def _last_stage_by_name(stages: tuple[StageTimingFact, ...]) -> dict[str, StageTimingFact]:
    """The last observed occurrence of each stage (a retry supersedes)."""

    result: dict[str, StageTimingFact] = {}
    for stage in stages:
        if isinstance(stage, StageTimingFact):
            result[stage.stage] = stage
    return result


def _stage_span(
    job_id: UUID, stage: StageTimingFact, *, parent: str, span_id: str, extra: Mapping[str, object] | None = None,
) -> RawSpan:
    duration = max(0, int((stage.ended_at - stage.started_at).total_seconds() * 1000))
    return RawSpan(
        name=stage.stage,
        span_id=span_id,
        parent_span_id=parent,
        start=stage.started_at,
        end=stage.ended_at,
        attributes={"job_id": job_id, "outcome": stage.outcome, "duration_ms": duration, **(extra or {})},
    )


# ---------------------------------------------------------------------------
# M8.1: in-process stage timings and the search query, keyed by job id
# ---------------------------------------------------------------------------

#: ``log_metric`` ``stage`` values that become answer-trace spans.
_STAGE_SPAN_BY_METRIC: Mapping[str, str] = {
    "query_embedding": "embedding",
    "qdrant_query": "qdrant_search",
    "rerank": "rerank",
    "neighbor_lookup": "neighbor_lookup",
    "library_retrieval": "retrieval",
}
#: ``job_phase`` values (``raven_job_service._stage_timing``) that do.
_STAGE_SPAN_BY_JOB_PHASE: Mapping[str, str] = {
    "delivery_callback": "delivery",
    "delivery_receipt": "delivery",
}
#: Stages whose several events merge into one span (first start, last end).
_MERGED_STAGES = frozenset({"delivery"})
_MAX_FACT_JOBS = 2_048
_MAX_STAGES_PER_JOB = 64
_MAX_RUNS_PER_JOB = 16
_MAX_CAPTURED_QUERY_CHARACTERS = 8_192


@dataclass
class _JobFacts:
    stages: list[StageTimingFact] = field(default_factory=list)
    search_query: str | None = field(default=None, repr=False)
    rewritten_query: str | None = field(default=None, repr=False)
    model_runs: list[ModelRunFact] = field(default_factory=list, repr=False)
    verification: VerificationLifecycle = field(default_factory=VerificationLifecycle, repr=False)
    retrieval_candidates: RetrievalTraceFacts | None = field(default=None, repr=False)
    requeues: list[RequeueFact] = field(default_factory=list)
    message_created_at: datetime | None = None
    answer_check: AnswerCheckFact | None = None

    def apply(self, record: JobTraceRecord) -> JobTraceRecord:
        merged: dict[str, StageTimingFact] = {}
        ordered: list[StageTimingFact] = []
        for stage in self.stages:
            if stage.stage in _MERGED_STAGES and stage.stage in merged:
                first = merged[stage.stage]
                combined = StageTimingFact(
                    stage=stage.stage,
                    started_at=min(first.started_at, stage.started_at),
                    ended_at=max(first.ended_at, stage.ended_at),
                    outcome="failure" if "failure" in {first.outcome, stage.outcome} else stage.outcome,
                )
                merged[stage.stage] = combined
                ordered = [combined if item is first else item for item in ordered]
                continue
            merged[stage.stage] = stage
            ordered.append(stage)
        return replace(
            record,
            model_runs=tuple(self.model_runs) or record.model_runs,
            verification_expectation=self.verification.expectation(
                question=record.question_text, final_answer=record.answer_text,
                completions=self.model_runs, digest=text_expectation),
            stage_timings=tuple(ordered) or record.stage_timings,
            search_query=self.search_query if self.search_query is not None else record.search_query,
            rewritten_query=self.rewritten_query if self.rewritten_query is not None else record.rewritten_query,
            retrieval_candidates=(
                self.retrieval_candidates if self.retrieval_candidates is not None else record.retrieval_candidates
            ),
            requeues=tuple(self.requeues) or record.requeues,
            message_created_at=(
                self.message_created_at if self.message_created_at is not None else record.message_created_at
            ),
            answer_check=self.answer_check if self.answer_check is not None else record.answer_check,
        )


class JobTraceFactBuffer:
    """A bounded, thread-safe, in-process side channel keyed by job id.

    It holds only what the database does not: stage timings observed from
    the safe metric stream, the search query a job actually used and, since
    M8.2, every model call of the job.  Old jobs are evicted first; nothing
    here ever blocks, raises or persists.
    """

    def __init__(
        self,
        *,
        max_jobs: int = _MAX_FACT_JOBS,
        max_stages_per_job: int = _MAX_STAGES_PER_JOB,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._max_jobs = max_jobs
        self._max_stages = max_stages_per_job
        self._clock = clock
        self._lock = threading.Lock()
        self._jobs: OrderedDict[UUID, _JobFacts] = OrderedDict()

    def __len__(self) -> int:
        return len(self._jobs)

    def _facts_for(self, job_id: UUID) -> _JobFacts:
        facts = self._jobs.get(job_id)
        if facts is None:
            facts = _JobFacts()
            self._jobs[job_id] = facts
            while len(self._jobs) > self._max_jobs:
                self._jobs.popitem(last=False)
        else:
            self._jobs.move_to_end(job_id)
        return facts

    def observe_safe_event(self, payload: Mapping[str, object]) -> None:
        """A ``scr.operational_metrics`` observer.  Never raises."""

        try:
            if payload.get("event") not in {"stage_end", "stage_failure"}:
                return
            job_id = _job_uuid(payload.get("job_id"))
            if job_id is None:
                return
            stage = payload.get("stage")
            phase = payload.get("job_phase")
            name = _STAGE_SPAN_BY_METRIC.get(stage) if isinstance(stage, str) else None
            if name is None and isinstance(phase, str):
                name = _STAGE_SPAN_BY_JOB_PHASE.get(phase)
            if name is None:
                return
            duration = payload.get("duration_ms")
            if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
                return
            ended = self._clock()
            outcome = payload.get("outcome")
            fact = StageTimingFact(
                stage=name,
                started_at=ended - timedelta(milliseconds=duration),
                ended_at=ended,
                outcome=outcome if outcome in {"success", "failure", "cancelled"} else "success",
            )
            with self._lock:
                facts = self._facts_for(job_id)
                if len(facts.stages) < self._max_stages:
                    facts.stages.append(fact)
        except Exception:
            return

    def record_retrieval_query(
        self, job_id: UUID | str, *, search_query: object, query_rewrite_status: object,
    ) -> None:
        """Remember the query a job searched with.  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None or not isinstance(search_query, str):
                return
            text = search_query[:_MAX_CAPTURED_QUERY_CHARACTERS]
            with self._lock:
                facts = self._facts_for(parsed)
                facts.search_query = text
                facts.rewritten_query = text if query_rewrite_status == "rewrite_used" else None
        except Exception:
            return

    def record_retrieval_candidates(self, job_id: UUID | str, facts: object, *, keep_text: bool = True) -> None:
        """Remember one retrieval's candidates (the last retrieval wins).  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None or not isinstance(facts, RetrievalTraceFacts):
                return
            kept = facts if keep_text else facts.without_text()
            with self._lock:
                self._facts_for(parsed).retrieval_candidates = kept
        except Exception:
            return

    def record_requeue(self, job_id: UUID | str | None, *, failure_kind: object, delay_seconds: object) -> None:
        """Remember one pre-dispatch requeue of a job and when it is due.  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None or not isinstance(failure_kind, str):
                return
            if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)) or not 0 <= delay_seconds < 86_400:
                return
            now = self._clock()
            fact = RequeueFact(
                failure_kind=failure_kind, requeued_at=now, available_at=now + timedelta(seconds=float(delay_seconds)),
            )
            with self._lock:
                facts = self._facts_for(parsed)
                if len(facts.requeues) < self._max_stages:
                    facts.requeues.append(fact)
        except Exception:
            return

    def record_request_entry(self, job_id: UUID | str | None, *, message_created_at: object) -> None:
        """Remember when the student's message was created.  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if (
                parsed is None or not isinstance(message_created_at, datetime)
                or message_created_at.tzinfo is None or message_created_at.utcoffset() is None
            ):
                return
            with self._lock:
                self._facts_for(parsed).message_created_at = message_created_at.astimezone(UTC)
        except Exception:
            return

    def record_answer_check(self, job_id: UUID | str | None, check: object, *, run_id: object = None) -> None:
        """Remember the v10 answer check of a job (the last check wins).  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None or not isinstance(check, AnswerCheck):
                return
            fact = AnswerCheckFact(check=check, run_id=_job_uuid(run_id), checked_at=self._clock())
            with self._lock:
                self._facts_for(parsed).answer_check = fact
        except Exception:
            return

    def record_model_run(self, job_id: UUID | str | None, fact: object) -> None:
        """Remember one model call of a job (M8.2).  Never raises."""

        try:
            parsed = _job_uuid(job_id)
            if parsed is None or not isinstance(fact, ModelRunFact):
                return
            with self._lock:
                facts = self._facts_for(parsed)
                if fact.started_at is None or any(item.run_id == fact.run_id for item in facts.model_runs):
                    facts.verification.loss_detected = True
                if len(facts.model_runs) < _MAX_RUNS_PER_JOB:
                    facts.model_runs.append(fact)
                else:
                    facts.verification.loss_detected = True
        except Exception:
            return

    def verification_event(self, job_id, event, **values):
        """Bounded diagnostic state only; never changes job execution."""
        try:
            parsed = _job_uuid(job_id)
            if parsed is None:
                return None
            with self._lock:
                state = self._facts_for(parsed).verification
                if event == "claim":
                    return state.claim(attempts=values.get("attempts"), lease_fence=values.get("lease_fence"))
                if event == "token":
                    return state.current_token(values.get("lease_fence"))
                if event == "requeue":
                    state.requeue(values.get("lease_fence"))
                elif event == "plan":
                    state.plan_answer(values.get("token"), values.get("run_id"))
                elif event == "start":
                    state.start(values.get("token"), values.get("fact"))
                elif event == "bind":
                    state.bind(values.get("token"), values.get("run_id"))
                elif event == "no_answer":
                    state.no_answer(values.get("token"), values.get("reason"))
                elif event == "reject":
                    state.reject_answer(values.get("token"), values.get("run_id"))
                else:
                    state.loss_detected = True
        except Exception:
            return None
        return None

    def take(self, job_id: UUID) -> _JobFacts | None:
        with self._lock:
            return self._jobs.pop(job_id, None)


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
class SyncTraceExporter(Protocol):
    """A tracing backend callable from a plain thread (the library worker)."""

    def export_sync(self, trace: RedactedTrace) -> None: ...


@runtime_checkable
class JobTraceSink(Protocol):
    """What the dispatcher calls at job completion.  Must never block or raise."""

    def submit_job_completed(self, job_id: UUID | str) -> bool: ...


class NullTraceExporter:
    """Accepts a redacted trace and does nothing with it."""

    async def export(self, trace: RedactedTrace) -> None:
        return None

    def export_sync(self, trace: RedactedTrace) -> None:
        return None


class NullJobTraceSink:
    """The default sink: tracing is disabled, nothing is queued or built."""

    def submit_job_completed(self, job_id: UUID | str) -> bool:
        return False

    def record_retrieval_query(self, job_id: UUID | str, *, search_query: object, query_rewrite_status: object) -> None:
        return None

    def record_model_run(self, job_id: UUID | str | None, fact: object) -> None:
        return None

    def record_retrieval_candidates(self, job_id: UUID | str, facts: object) -> None:
        return None

    def record_requeue(self, job_id: UUID | str | None, *, failure_kind: object, delay_seconds: object) -> None:
        return None

    def record_request_entry(self, job_id: UUID | str | None, *, message_created_at: object) -> None:
        return None

    def record_answer_check(self, job_id: UUID | str | None, check: object, *, run_id: object = None) -> None:
        return None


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
        concurrency: int = 1,
    ) -> None:
        # Plan 2026-11-11 wave 5 (``RAG_TRACE_EXPORT_CONCURRENCY``): jobs whose
        # traces are loaded and built at once; 1 is the earlier one-by-one drain.
        if not isinstance(concurrency, int) or isinstance(concurrency, bool) or not 1 <= concurrency <= 32:
            raise ValueError("trace export concurrency must be an integer in 1..32")
        self._concurrency = concurrency
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
            raise ValueError("trace queue capacity must be a positive integer")
        self._loader = loader
        self._retirement_fence = None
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
        #: In-process facts the database does not hold (M8.1).
        self.facts = JobTraceFactBuffer(max_jobs=max(_MAX_FACT_JOBS, capacity * 4))

    def set_retirement_fence(self, fence) -> None:
        self._retirement_fence = fence

    def observe_safe_event(self, payload: Mapping[str, object]) -> None:
        """Feed one safe metric event to the fact buffer.  Never raises."""

        self.facts.observe_safe_event(payload)

    def record_retrieval_query(self, job_id: UUID | str, *, search_query: object, query_rewrite_status: object) -> None:
        """Remember the search query one job used.  Never raises or blocks."""

        self.facts.record_retrieval_query(job_id, search_query=search_query, query_rewrite_status=query_rewrite_status)

    def record_model_run(self, job_id: UUID | str | None, fact: object) -> None:
        """Remember one model call of a job (M8.2).  Never raises or blocks."""

        self.facts.record_model_run(job_id, fact)

    def record_retrieval_candidates(self, job_id: UUID | str, facts: object) -> None:
        """Remember one retrieval's candidates.  Text is kept only in ``full`` mode."""

        self.facts.record_retrieval_candidates(job_id, facts, keep_text=self.captures_full_text)

    def record_requeue(self, job_id: UUID | str | None, *, failure_kind: object, delay_seconds: object) -> None:
        """Remember one pre-dispatch requeue (cold-model waits).  Never raises or blocks."""

        self.facts.record_requeue(job_id, failure_kind=failure_kind, delay_seconds=delay_seconds)

    def record_request_entry(self, job_id: UUID | str | None, *, message_created_at: object) -> None:
        """Remember when the student's message was created.  Never raises or blocks."""

        self.facts.record_request_entry(job_id, message_created_at=message_created_at)

    def record_answer_check(self, job_id: UUID | str | None, check: object, *, run_id: object = None) -> None:
        """Remember the v10 answer check of a job (plan P3).  Never raises or blocks."""

        self.facts.record_answer_check(job_id, check, run_id=run_id)

    @property
    def captures_full_text(self) -> bool:
        return self._redactor.mode == "full"

    def record_verification_event(self, job_id, event, **values):
        if self.captures_full_text:
            return self.facts.verification_event(job_id, event, **values)
        return None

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
        while processed < self._capacity:
            batch: list[tuple[UUID, float]] = []
            while len(batch) < self._concurrency and processed + len(batch) < self._capacity:
                try:
                    batch.append(self._queue.get_nowait())
                except Empty:
                    break
            if not batch:
                break
            processed += len(batch)
            results = await asyncio.gather(
                *(self._process(job_id, enqueued_at) for job_id, enqueued_at in batch), return_exceptions=True,
            )
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    self.counters.failed += 1
        return processed

    async def _process(self, job_id: UUID, enqueued_at: float) -> None:
        if self._clock() - enqueued_at > self._max_age_seconds:
            self.counters.dropped_stale += 1
            return
        facts = self.facts.take(job_id)
        record = await asyncio.to_thread(self._loader.load_job_trace, job_id)
        if record is None:
            self.counters.not_found += 1
            return
        if self._retirement_fence is not None:
            def emit(current):
                if facts is not None:
                    current = facts.apply(current)
                redacted = self._redactor.redact_trace(build_job_trace(current))
                if redacted is None:
                    raise ValueError('trace redaction failed')
                self._exporter.export_private(redacted, ledger=self._retirement_fence.ledger,
                    site=current.site, owner=current.owner_user_id, epoch=current.identity_epoch, job_id=current.job_id, kind='answer')
            accepted = await asyncio.wait_for(asyncio.to_thread(
                self._retirement_fence.answer, record, self._loader.load_job_trace, emit),
                timeout=self._export_timeout_seconds)
            if not accepted:
                self.counters.not_found += 1
                return
        else:
            if facts is not None:
                record = facts.apply(record)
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
    observer = sink.observe_safe_event
    add_safe_event_observer(observer)
    task = asyncio.create_task(sink.run(stop), name="p11-trace-export")
    try:
        yield sink
    finally:
        remove_safe_event_observer(observer)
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
    require_trace_ports(exporter_factory=exporter_factory, loader_factory=loader_factory, needs_loader=True)
    assert exporter_factory is not None and loader_factory is not None
    return job_trace_sink_from_settings(settings, loader=loader_factory(), exporter=exporter_factory(settings))


def require_trace_ports(*, exporter_factory: object, loader_factory: object = None, needs_loader: bool) -> None:
    """Refuse an enabled tracing configuration this process cannot serve."""

    if exporter_factory is None:
        raise TraceConfigurationRefused(
            "RAG_TRACE_EXPORT_ENABLED=true but no trace exporter backend is composed for this process"
        )
    if needs_loader and loader_factory is None:
        raise TraceConfigurationRefused(
            "RAG_TRACE_EXPORT_ENABLED=true but no job-trace loader is composed for this process"
        )


def job_trace_sink_from_settings(
    settings: TraceExportSettings, *, loader: JobTraceLoader, exporter: TraceExporter,
) -> JobTraceSink:
    """Build the bounded sink from already validated settings and ports."""

    if not settings.enabled:
        return NULL_JOB_TRACE_SINK
    return BoundedJobTraceSink(
        loader=loader,
        exporter=exporter,
        redactor=TraceRedactor.from_settings(settings),
        capacity=settings.queue_capacity,
        max_age_seconds=settings.max_age_seconds,
        concurrency=settings.export_concurrency,
    )


# ---------------------------------------------------------------------------
# M8.1: library ingestion traces (one per index/reindex job attempt)
# ---------------------------------------------------------------------------

#: Each ingested chunk's text is cut to this many characters in the trace.
INGESTION_CHUNK_TEXT_LIMIT = 2_000
#: At most this many chunk spans per trace; ``chunk_count`` keeps the total.
MAX_INGESTION_CHUNK_SPANS = 500


@dataclass(frozen=True)
class IngestionChunkFact:
    """One chunk the worker produced, as it was embedded and upserted."""

    index: int
    text: str = field(repr=False)
    characters: int = 0
    token_count: int | None = None
    page: int | None = None
    pages: tuple[int, ...] = ()


@dataclass(frozen=True)
class IngestionTraceRecord:
    """One library index/reindex job attempt, observed by the worker in process."""

    job_id: UUID
    kind: str
    resource_id: UUID
    version_id: UUID
    scope: str | None = None
    owner_user_id: str | None = field(default=None, repr=False)
    identity_site: str | None = field(default=None, repr=False)
    identity_epoch: str | None = field(default=None, repr=False)
    index_profile: str | None = None
    source_kind: str | None = None
    source_name: str | None = field(default=None, repr=False)
    source_media_type: str | None = field(default=None, repr=False)
    traceparent: str | None = None
    attempts: int | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    outcome: str = "completed"
    failure_code: str | None = None
    extracted_characters: int | None = None
    chunk_count: int | None = None
    chunks: tuple[IngestionChunkFact, ...] = ()
    stages: tuple[StageTimingFact, ...] = ()
    #: M13 T12: the pages a tolerant (LMS) extraction left out, as
    #: ``(0-based page, reason)``; never text.  Empty for an upload.
    skipped_pages: tuple[tuple[int, str], ...] = ()
    source_page_count: int | None = None
    # Tracing coverage (2026-11-01).  Placement and title are text (``full``
    # mode only); ``upload_channel`` is ``admin_upload``, ``student_upload`` or
    # ``lms_sync``.  ``job_created_at``/``job_available_at`` are the durable
    # ``rag_library_jobs`` times and ``claimed_at`` the worker's claim, so
    # ``queue_wait`` is the time the attempt waited to be picked up.  The OCR
    # facts are observed in the extraction itself (``ExtractionObservation``).
    course_ref: str | None = field(default=None, repr=False)
    chapter_ref: str | None = field(default=None, repr=False)
    lesson_ref: str | None = field(default=None, repr=False)
    resource_title: str | None = field(default=None, repr=False)
    upload_channel: str | None = None
    source_byte_size: int | None = None
    job_created_at: datetime | None = None
    job_available_at: datetime | None = None
    claimed_at: datetime | None = None
    ocr_page_count: int | None = None
    ocr_started_at: datetime | None = None
    ocr_ended_at: datetime | None = None


def _ingestion_queue_start(record: "IngestionTraceRecord") -> datetime | None:
    """When this attempt became claimable: ``available_at``, else ``created_at``."""

    for value in (record.job_available_at, record.job_created_at):
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value
    return None


def _skipped_page_attributes(record: "IngestionTraceRecord") -> dict[str, object]:
    if not record.skipped_pages and record.source_page_count is None:
        return {}
    attributes: dict[str, object] = {
        "source_page_count": record.source_page_count,
        "skipped_page_count": len(record.skipped_pages),
        # 1-based, as a student reads a page number.
        "skipped_pages": tuple(page + 1 for page, _ in record.skipped_pages),
    }
    for reason in LMS_PAGE_SKIP_REASONS:
        count = sum(1 for _, item in record.skipped_pages if item == reason)
        if count:
            attributes[f"skipped_{reason}"] = count
    return attributes


def build_ingestion_trace(record: IngestionTraceRecord) -> RawTrace:
    """Assemble the unredacted tree for one ingestion attempt.

    ``ingestion_job`` -> ``extraction`` -> ``chunking`` -> one ``chunk`` per
    chunk (text cut to :data:`INGESTION_CHUNK_TEXT_LIMIT`), then
    ``embeddings``, ``qdrant_upsert`` and ``publish`` -- each only when the
    worker observed it.  Chunking runs inside the extraction graph, so its
    interval is the extraction's.
    """

    attempt = record.attempts if isinstance(record.attempts, int) else 0
    root_id = _span_id(record.job_id, "ingestion", attempt)
    linked = trace_id_from_traceparent(record.traceparent)
    trace_id = linked or hashlib.sha256(f"m81-ingestion-trace-v1\x1f{record.job_id}".encode("utf-8")).hexdigest()[:32]
    chunk_total = record.chunk_count if record.chunk_count is not None else len(record.chunks)
    queue_start = _ingestion_queue_start(record)
    queue_end = record.claimed_at if isinstance(record.claimed_at, datetime) else record.started_at
    queued = _milliseconds(queue_start, queue_end)
    root_start = record.started_at
    if queued is not None and queue_start is not None and (
        root_start is None or _not_after(queue_start, root_start)
    ):
        # The root covers the wait too, so ``queue_wait`` sits inside it.
        root_start = queue_start
    spans: list[RawSpan] = [
        RawSpan(
            name="ingestion_job",
            span_id=root_id,
            parent_span_id=None,
            start=root_start,
            end=record.completed_at,
            attributes={
                "job_id": record.job_id,
                "ingestion_kind": record.kind,
                "resource_id": record.resource_id,
                "version_id": record.version_id,
                "library_scope": record.scope,
                "student_user_id": record.owner_user_id,
                "index_profile": record.index_profile,
                "source_kind": record.source_kind,
                "source_name": record.source_name,
                "source_media_type": record.source_media_type,
                "ingestion_outcome": record.outcome,
                "ingestion_failure_code": record.failure_code,
                "attempts": record.attempts,
                "chunk_count": chunk_total,
                "extracted_characters": record.extracted_characters,
                "upload_channel": record.upload_channel,
                "source_byte_size": record.source_byte_size,
                "course_ref": record.course_ref,
                "chapter_ref": record.chapter_ref,
                "lesson_ref": record.lesson_ref,
                "resource_title": record.resource_title,
                **_skipped_page_attributes(record),
            },
        )
    ]
    if queued is not None:
        spans.append(RawSpan(
            name="queue_wait",
            span_id=_span_id(record.job_id, "ingestion", attempt, "queue_wait"),
            parent_span_id=root_id,
            start=queue_start,
            end=queue_end,
            attributes={
                "job_id": record.job_id,
                "duration_ms": queued,
                "job_age_ms": _milliseconds(record.job_created_at, queue_end),
            },
        ))
    stages = _last_stage_by_name(record.stages)
    extraction = stages.get("extraction")
    extraction_span = None
    if extraction is not None:
        extraction_span = _span_id(record.job_id, "ingestion", attempt, "extraction")
        spans.append(_stage_span(record.job_id, extraction, parent=root_id, span_id=extraction_span, extra={
            "extracted_characters": record.extracted_characters,
        }))
    ocr_duration = _milliseconds(record.ocr_started_at, record.ocr_ended_at)
    if ocr_duration is not None and isinstance(record.ocr_page_count, int):
        spans.append(RawSpan(
            name="ocr",
            span_id=_span_id(record.job_id, "ingestion", attempt, "ocr"),
            parent_span_id=extraction_span or root_id,
            start=record.ocr_started_at,
            end=record.ocr_ended_at,
            attributes={"job_id": record.job_id, "ocr_page_count": record.ocr_page_count, "duration_ms": ocr_duration},
        ))
    if record.chunks:
        chunking_span = _span_id(record.job_id, "ingestion", attempt, "chunking")
        spans.append(RawSpan(
            name="chunking",
            span_id=chunking_span,
            parent_span_id=extraction_span or root_id,
            start=extraction.started_at if extraction is not None else record.started_at,
            end=extraction.ended_at if extraction is not None else record.started_at,
            attributes={"job_id": record.job_id, "chunk_count": chunk_total},
        ))
        for chunk in record.chunks[:MAX_INGESTION_CHUNK_SPANS]:
            spans.append(RawSpan(
                name="chunk",
                span_id=_span_id(record.job_id, "ingestion", attempt, "chunk", chunk.index),
                parent_span_id=chunking_span,
                start=extraction.ended_at if extraction is not None else record.started_at,
                end=extraction.ended_at if extraction is not None else record.started_at,
                attributes={
                    "chunk_index": chunk.index,
                    "chunk_characters": chunk.characters,
                    "token_count": chunk.token_count,
                    "page": chunk.page,
                    "pages": chunk.pages,
                    "chunk_text": chunk.text[:INGESTION_CHUNK_TEXT_LIMIT],
                },
            ))
    for name in ("embeddings", "qdrant_upsert", "publish"):
        stage = stages.get(name)
        if stage is not None:
            spans.append(_stage_span(
                record.job_id, stage, parent=root_id, span_id=_span_id(record.job_id, "ingestion", attempt, name),
                extra={"chunk_count": chunk_total} if name != "publish" else None,
            ))
    return RawTrace(trace_id=trace_id, spans=tuple(spans))


@dataclass(frozen=True)
class LmsSyncTraceRecord:
    """One LMS sync job attempt (M13 T12): what it read and did, as counts only.

    No lesson title, body, file name or student field: the sync's summary is
    numbers and closed codes, whatever the trace mode.
    """

    job_id: UUID
    attempts: int | None = None
    traceparent: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    outcome: str = "completed"
    failure_code: str | None = None
    full: bool | None = None
    catalogue_courses: int | None = None
    catalogue_chapters: int | None = None
    catalogue_lessons: int | None = None
    lessons_read: int | None = None
    staged: int | None = None
    unchanged: int | None = None
    reindexed: int | None = None
    withdrawn: int | None = None
    failed: int | None = None
    failure_codes: tuple[tuple[str, int], ...] = ()


def build_lms_sync_trace(record: LmsSyncTraceRecord) -> RawTrace:
    """One ``lms_sync_job`` span carrying the run's counts."""

    attempt = record.attempts if isinstance(record.attempts, int) else 0
    linked = trace_id_from_traceparent(record.traceparent)
    trace_id = linked or hashlib.sha256(f"m13-lms-sync-trace-v1\x1f{record.job_id}".encode("utf-8")).hexdigest()[:32]
    attributes: dict[str, object] = {
        "job_id": record.job_id,
        "attempts": record.attempts,
        "ingestion_outcome": record.outcome,
        "ingestion_failure_code": record.failure_code,
        "lms_sync_full": record.full,
        "lms_catalogue_courses": record.catalogue_courses,
        "lms_catalogue_chapters": record.catalogue_chapters,
        "lms_catalogue_lessons": record.catalogue_lessons,
        "lms_lessons_read": record.lessons_read,
        "lms_staged": record.staged,
        "lms_unchanged": record.unchanged,
        "lms_reindexed": record.reindexed,
        "lms_withdrawn": record.withdrawn,
        "lms_failed": record.failed,
    }
    for code, count in record.failure_codes:
        if code in LMS_SYNC_FAILURE_CODES:
            attributes[f"lms_failure_{code}"] = count
    return RawTrace(trace_id=trace_id, spans=(RawSpan(
        name="lms_sync_job",
        span_id=_span_id(record.job_id, "lms_sync", attempt),
        parent_span_id=None,
        start=record.started_at,
        end=record.completed_at,
        attributes={key: value for key, value in attributes.items() if value is not None},
    ),))


class NullIngestionTraceSink:
    """Ingestion tracing is disabled: nothing is collected, queued or built."""

    enabled = False

    def submit_ingestion(self, record: IngestionTraceRecord) -> bool:
        return False

    def submit_lms_sync(self, record: LmsSyncTraceRecord) -> bool:
        return False

    def close(self) -> None:
        return None


NULL_INGESTION_TRACE_SINK = NullIngestionTraceSink()


class BoundedIngestionTraceSink:
    """A bounded, drop-when-full queue drained by one daemon thread.

    The library worker is synchronous, so the drain is a thread, not a task.
    :meth:`submit_ingestion` is one ``put_nowait``; building, redaction and
    export happen on the thread, and a failure there is counted, never raised.
    """

    enabled = True

    def __init__(
        self,
        *,
        exporter: SyncTraceExporter,
        redactor: TraceRedactor,
        capacity: int,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
            raise ValueError("trace queue capacity must be a positive integer")
        self._exporter = exporter
        self._retirement_fence = None
        self._redactor = redactor
        self._capacity = capacity
        self._poll_seconds = poll_seconds
        self._queue: Queue[IngestionTraceRecord | LmsSyncTraceRecord] = Queue(maxsize=capacity)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.counters = TraceSinkCounters()

    def set_retirement_fence(self, fence) -> None:
        self._retirement_fence = fence

    @property
    def capacity(self) -> int:
        return self._capacity

    def pending(self) -> int:
        return self._queue.qsize()

    def submit_lms_sync(self, record: LmsSyncTraceRecord) -> bool:
        """Queue one finished LMS sync attempt (M13 T12).  Never raises."""

        if not isinstance(record, LmsSyncTraceRecord):
            self.counters.dropped_invalid += 1
            return False
        return self._submit(record)

    def submit_ingestion(self, record: IngestionTraceRecord) -> bool:
        """Queue one finished attempt.  ``False`` means it was dropped.  Never raises."""

        if not isinstance(record, IngestionTraceRecord):
            self.counters.dropped_invalid += 1
            return False
        return self._submit(record)

    def _submit(self, record: IngestionTraceRecord | LmsSyncTraceRecord) -> bool:
        try:
            if not isinstance(record, (IngestionTraceRecord, LmsSyncTraceRecord)):
                self.counters.dropped_invalid += 1
                return False
            self._queue.put_nowait(record)
        except Full:
            self.counters.dropped_full += 1
            return False
        except Exception:
            self.counters.dropped_invalid += 1
            return False
        self.counters.submitted += 1
        return True

    def drain_once(self) -> int:
        """Export what is queued now (at most ``capacity`` items).  Never raises."""

        processed = 0
        for _ in range(self._capacity):
            try:
                record = self._queue.get_nowait()
            except Empty:
                break
            processed += 1
            try:
                def emit(value):
                    built = build_lms_sync_trace(value) if isinstance(value, LmsSyncTraceRecord) else build_ingestion_trace(value)
                    redacted = self._redactor.redact_trace(built)
                    if redacted is None:
                        raise ValueError('trace redaction failed')
                    if self._retirement_fence is not None and isinstance(value, IngestionTraceRecord) and value.scope != 'public':
                        self._exporter.export_private(redacted, ledger=self._retirement_fence.ledger,
                            site=value.identity_site, owner=value.owner_user_id, epoch=value.identity_epoch, job_id=value.job_id, kind='ingestion')
                    else:
                        self._exporter.export_sync(redacted)
                if self._retirement_fence is not None and isinstance(record, IngestionTraceRecord) and record.scope != 'public':
                    if not self._retirement_fence.ingestion(record, emit):
                        self.counters.not_found += 1
                        continue
                else:
                    emit(record)
                self.counters.exported += 1
            except Exception:
                self.counters.failed += 1
        return processed

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="m81-ingestion-trace-export", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.drain_once():
                continue
            self._stop.wait(self._poll_seconds)

    def close(self, *, timeout: float = 2.0) -> None:
        """Stop the drain thread; whatever is still queued is dropped."""

        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        closer = getattr(self._exporter, "close", None)
        if callable(closer):
            with suppress(Exception):
                closer()


def ingestion_trace_sink_from_environment(
    *,
    exporter_factory: Callable[[TraceExportSettings], SyncTraceExporter] | None,
    environ: Mapping[str, str] | None = None,
) -> NullIngestionTraceSink | BoundedIngestionTraceSink:
    """Compose the worker's ingestion-trace sink, or refuse to start.

    Disabled (the default): the null sink, and the factory is never called.
    """

    settings = TraceExportSettings.from_environment(environ)
    if not settings.enabled:
        return NULL_INGESTION_TRACE_SINK
    require_trace_ports(exporter_factory=exporter_factory, needs_loader=False)
    assert exporter_factory is not None
    sink = BoundedIngestionTraceSink(
        exporter=exporter_factory(settings),
        redactor=TraceRedactor.from_settings(settings),
        capacity=settings.queue_capacity,
    )
    sink.start()
    return sink


__all__ = [
    "BoundedIngestionTraceSink",
    "BoundedJobTraceSink",
    "COLD_START_FAILURE_KIND",
    "EvidenceFact",
    "FeedbackFact",
    "INGESTION_CHUNK_TEXT_LIMIT",
    "IngestionChunkFact",
    "IngestionTraceRecord",
    "JobTraceFactBuffer",
    "JobTraceLoader",
    "JobTraceRecord",
    "JobTraceSink",
    "LmsSyncTraceRecord",
    "MAX_INGESTION_CHUNK_SPANS",
    "ModelRunFact",
    "NeighborMergeFact",
    "NULL_INGESTION_TRACE_SINK",
    "NULL_JOB_TRACE_SINK",
    "NullIngestionTraceSink",
    "NullJobTraceSink",
    "NullTraceExporter",
    "RequeueFact",
    "RerankCandidateFact",
    "RetrievalTraceFacts",
    "AnswerCheckFact",
    "SearchCandidateFact",
    "StageTimingFact",
    "SyncTraceExporter",
    "TraceExporter",
    "TraceSinkCounters",
    "build_ingestion_trace",
    "build_job_trace",
    "build_lms_sync_trace",
    "ingestion_trace_sink_from_environment",
    "job_trace_sink_from_environment",
    "job_trace_sink_from_settings",
    "require_trace_ports",
    "running_job_trace_sink",
]

