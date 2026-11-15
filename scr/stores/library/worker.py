"""A fenced, local worker for durable library index and cleanup jobs.

The worker deliberately keeps database transactions short: claiming, recording
the immutable extraction, proving Qdrant write, and completion are separate
fenced transactions.  Model and Qdrant I/O never run while a database lock is
held.  A stale fence cannot activate, delete, or complete a version.

M13 T12: a worker handed an ``LmsSyncService`` also claims ``lms_sync`` jobs
(one at a time, under the same lease and fence) and queues a full
LMS reconciliation every ``RAVEN_LMS_SYNC_INTERVAL_SECONDS``, checking before
claim even while index/cleanup work remains available.  The sync only
stages versions and queues their ``index`` jobs; this same loop then indexes
them exactly like an upload.  A worker without the service never claims an
``lms_sync`` job.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import os
import sys
from time import monotonic, sleep
import json
from uuid import UUID
from pathlib import Path
from random import uniform
from threading import Event, Lock, Thread
from time import sleep
from typing import Callable, Literal

import httpx
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import SQLAlchemyError
from qdrant_client.http.exceptions import ApiException, ResponseHandlingException

from scr.DB.config import DatabaseSettings
from scr.stores.library.ingestion_construction import build_configured_library_ingestion_graph
from scr.shared import local_gpu_gate
from scr.shared.env_flags import (
    library_hybrid_enabled_from_environment as _library_hybrid_enabled_from_environment,
)
from scr.DB.database import create_session_factory
from scr.observability import SafeStageTimer, configure_observability_identity, log_metric, start_observability_span
from scr.stores.documents.extraction import (
    DocumentExtractionRejected,
    DocumentExtractionUnavailable,
    ExtractionObservation,
    observe_extraction,
)
from scr.stores.embeddings.gateway_admission import GatewayRefusedBeforeDispatch, batch_priority_headers
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import (
    BGEProviderResponseError,
    BGEProviderUnavailable,
)
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    HybridEmbeddingResponseError,
    HybridEmbeddingUnavailable,
    ModalBGEHybridEmbeddingProvider,
)
from scr.trace_export import (
    MAX_INGESTION_CHUNK_SPANS,
    NULL_INGESTION_TRACE_SINK,
    IngestionChunkFact,
    IngestionTraceRecord,
    LmsSyncTraceRecord,
    StageTimingFact,
    ingestion_trace_sink_from_environment,
)
from scr.trace_langsmith import langsmith_trace_exporter_factory

from .contracts import (
    LMS_SYNC_JOB_KIND,
    ClaimedCleanupContext,
    ClaimedIndexContext,
    ClaimedLibraryJob,
    LibraryConflict,
    LibraryNotFound,
    library_failure_code,
)
from .core import LibraryRepository
from .hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridQdrantError,
    LibraryHybridQdrantStore,
)
from .lms_alert import LmsSyncAlertSink
from .lms_sync import LmsSyncError, LmsSyncReport, LmsSyncService
from .model_wait import LibraryModelWaitSettings, ModelReadinessProbe, ModelWaitGate
from .pipeline import LibraryIndexPipeline, manifest_skipped_pages
from .qdrant import LibraryQdrantError, LibraryQdrantSettings
from .storage import LibraryOriginalStore

LOGGER = logging.getLogger("raven.library.worker")


@dataclass(frozen=True, slots=True)
class LibraryWorkerResult:
    job_id: str | None
    outcome: Literal["idle", "completed", "failed", "stale", "waiting_for_model"]
    kind: str | None = None


class _CleanupUnavailable(RuntimeError):
    """An idempotent external cleanup edge can safely be retried."""


class IngestionGatewayBackpressure(RuntimeError):
    """The gateway kept refusing batch work before dispatch; requeue the job.

    Raised only after every refusal in the bounded wait was marked
    ``not-dispatched``, so no GPU work started for the batch that gave up.  It
    is deliberately *not* a provider failure type: the batch planner bisects
    and immediately re-sends on those, which would hammer a gateway that has
    just asked batch traffic to back off.
    """


#: Re-sends of one batch after a ``not-dispatched`` refusal, and the total wait
#: across them.  Small on purpose: every re-send is a fresh paid call, and
#: once exhausted the durable job is requeued with core's own backoff instead.
BACKPRESSURE_MAX_RESENDS = 4
BACKPRESSURE_MAX_WAIT_SECONDS = 120.0
#: Used when a marked refusal has no usable ``Retry-After``.
BACKPRESSURE_DEFAULT_RETRY_AFTER_SECONDS = 5.0
#: Never re-send sooner than this, even if the gateway says ``0``.
BACKPRESSURE_MIN_RETRY_AFTER_SECONDS = 1.0
#: How often an idle LMS worker asks whether the periodic full sync is due.
_LMS_SYNC_CHECK_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class LibraryWorkerRuntimeSettings:
    """Bounded worker-only timing for cold embedding startup.

    Interactive callers intentionally retain the provider's shorter default.
    A durable ingestion worker gets the same bounded cold-start window as the
    isolated Gateway and a lease long enough for that one request plus its
    fenced persistence work.
    """

    poll_seconds: float
    lease_seconds: int
    embedding_timeout_seconds: float
    embedding_min_interval_seconds: float = 0.0
    allowed_job_ids: frozenset[UUID] | None = None

    @classmethod
    def from_environment(cls) -> "LibraryWorkerRuntimeSettings":
        try:
            poll_seconds = float(os.getenv("RAVEN_LIBRARY_JOB_POLL_SECONDS", "1"))
            embedding_timeout_seconds = float(os.getenv("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS", "660"))
            embedding_min_interval_seconds = float(os.getenv("RAVEN_LIBRARY_INGEST_EMBEDDING_MIN_INTERVAL_SECONDS", "0"))
            lease_seconds = int(os.getenv("RAVEN_LIBRARY_JOB_LEASE_SECONDS", "720"))
        except ValueError as error:
            raise RuntimeError("library worker timing configuration is invalid") from error
        if not 0.05 <= poll_seconds <= 60:
            raise RuntimeError("RAVEN_LIBRARY_JOB_POLL_SECONDS must be 0.05..60")
        # 660 seconds matches the current isolated Gateway request ceiling.
        # Keep a bounded operational maximum instead of allowing an accidental
        # indefinitely waiting background job.
        if not 1 <= embedding_timeout_seconds <= 660:
            raise RuntimeError("RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS must be 1..660")
        if not 0 <= embedding_min_interval_seconds <= 60:
            raise RuntimeError("RAVEN_LIBRARY_INGEST_EMBEDDING_MIN_INTERVAL_SECONDS must be 0..60")
        if not 1 <= lease_seconds <= 3_600:
            raise RuntimeError("RAVEN_LIBRARY_JOB_LEASE_SECONDS must be 1..3600")
        if lease_seconds < embedding_timeout_seconds + 30:
            raise RuntimeError("RAVEN_LIBRARY_JOB_LEASE_SECONDS must cover embedding timeout plus 30 seconds")
        return cls(
            poll_seconds=poll_seconds,
            lease_seconds=lease_seconds,
            embedding_timeout_seconds=embedding_timeout_seconds,
            embedding_min_interval_seconds=embedding_min_interval_seconds,
            allowed_job_ids=library_allowed_job_ids_from_environment(),
        )


class _PacedEmbedder:
    """Worker-only pacing and gateway backpressure for every ingestion batch.

    Every semantic and final index batch the worker sends passes through here,
    including each half the batch planner re-sends, so this is the one place
    that decides *how* batch work waits:

    * a minimum interval between dispatches (off by default, ``0.0``);
    * **backpressure**: a ``429``/``503`` the gateway marked
      ``X-RAG-Dispatch-State: not-dispatched`` proves no GPU work started, so
      the same batch is re-sent after ``Retry-After`` -- the gateway refuses
      batch first, and this is what turns that refusal into students getting
      the capacity instead of ingestion failing.  The wait is bounded; past the
      bound the job is requeued (``IngestionGatewayBackpressure``).
    * an **unmarked** failure is never waited on or re-sent here: it may have
      reached the GPU, so it propagates unchanged to the existing handling.

    The *priority* of these requests is not decided here: the worker's own
    transport carries ``X-RAG-Priority: batch`` (``build_library_embedding_http_client``).
    """

    def __init__(
        self,
        wrapped,
        *,
        minimum_interval_seconds: float,
        clock=monotonic,
        sleeper=sleep,
        backpressure_max_resends: int = BACKPRESSURE_MAX_RESENDS,
        backpressure_max_wait_seconds: float = BACKPRESSURE_MAX_WAIT_SECONDS,
    ):
        self._wrapped, self._minimum, self._clock, self._sleeper = wrapped, minimum_interval_seconds, clock, sleeper
        self._max_resends = backpressure_max_resends
        self._max_wait = backpressure_max_wait_seconds
        self._last = None

    def embed_texts(self, texts, **kwargs):
        return self.embed_texts_with_dispatch_guard(texts, **kwargs)

    def embed_texts_with_dispatch_guard(self, texts, *, before_dispatch=None, **kwargs):
        waited = 0.0
        resends = 0
        while True:
            if self._last is not None:
                remaining = self._minimum - (self._clock() - self._last)
                if remaining > 0:
                    self._sleeper(remaining)
            if before_dispatch is not None:
                if resends:
                    try:
                        before_dispatch()
                    except TimeoutError as error:
                        # A caller deadline (semantic chunking) that expired
                        # while we honoured the gateway's backpressure is a
                        # capacity condition, not a defect in the document:
                        # requeue rather than fail it permanently.
                        raise IngestionGatewayBackpressure(
                            "ingestion deadline passed while the gateway refused batch work"
                        ) from error
                else:
                    before_dispatch()
            try:
                result = self._wrapped.embed_texts(texts, **kwargs)
            except GatewayRefusedBeforeDispatch as refusal:
                self._last = self._clock()
                hinted = refusal.retry_after_seconds
                delay = max(
                    BACKPRESSURE_MIN_RETRY_AFTER_SECONDS,
                    float(hinted) if hinted is not None else BACKPRESSURE_DEFAULT_RETRY_AFTER_SECONDS,
                )
                if resends >= self._max_resends or waited + delay > self._max_wait:
                    raise IngestionGatewayBackpressure(
                        "the gateway kept refusing batch work before dispatch"
                    ) from refusal
                self._sleeper(delay)
                waited += delay
                resends += 1
                continue
            self._last = self._clock()
            return result

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def library_allowed_job_ids_from_environment() -> frozenset[UUID] | None:
    """Absent = ordinary worker; JSON [] = no claims, never broad fallback."""
    raw = os.getenv("RAVEN_LIBRARY_ALLOWED_JOB_IDS")
    if raw is None:
        return None
    try:
        if len(raw) > 4096:
            raise ValueError()
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError()
        if any(not isinstance(value, str) or str(UUID(value)) != value for value in values):
            raise ValueError()
        parsed = frozenset(UUID(value) for value in values)
        if len(parsed) != len(values):
            raise ValueError()
        return parsed
    except (ValueError, TypeError, AttributeError) as error:
        raise RuntimeError("RAVEN_LIBRARY_ALLOWED_JOB_IDS must be a unique canonical UUID JSON list") from error


def library_hybrid_enabled_from_environment() -> bool:
    """Read the server-owned hybrid profile gate through the one shared parse.

    The worker and the query side previously used two different parsers, so a
    value such as ``on`` enabled hybrid retrieval in the job service while
    crashing this worker.  ``scr.shared.env_flags`` now owns the accepted
    input set and the failure for every process.
    """

    return _library_hybrid_enabled_from_environment()


#: The historical profile name: readable on old rows, never indexed (D1).
DENSE_V1_HISTORICAL_PROFILE = "dense-v1"


def require_library_hybrid_enabled() -> None:
    """Refuse to run the library without hybrid-v1, its only index profile (D1)."""

    if not library_hybrid_enabled_from_environment():
        raise RuntimeError("the library indexes only hybrid-v1 and needs RAVEN_LIBRARY_HYBRID_ENABLED=true")


def build_library_embedding_http_client(settings: LibraryWorkerRuntimeSettings) -> httpx.Client:
    """Create the long-lived worker client with its bounded ingest timeout.

    This transport carries nothing but durable ingestion, so it declares the
    gateway's ``batch`` priority class on every request it sends: exactly one
    ``X-RAG-Priority: batch`` header, set once as a client default
    (``docs/env-contract.md`` §5.22a).  The provider classes are shared with a
    student's search, which builds its own client and sends no header, so the
    class is decided here, by the caller's context, and never by a provider.
    """

    return httpx.Client(
        follow_redirects=False,
        headers=batch_priority_headers(),
        timeout=httpx.Timeout(settings.embedding_timeout_seconds, connect=10, pool=5),
    )


class _LeaseHeartbeat:
    """Renew one fenced lease while synchronous extraction/provider I/O runs."""

    def __init__(self, worker: "LibraryWorker", *, job_id, lease_fence: int) -> None:
        self._worker = worker
        self._job_id = job_id
        self._lease_fence = lease_fence
        self._stop = Event()
        self._lock = Lock()
        self._failure: Exception | None = None
        self._thread: Thread | None = None

    def __enter__(self) -> "_LeaseHeartbeat":
        interval = max(1.0, min(30.0, self._worker._lease_seconds / 3))

        def renew_periodically() -> None:
            while not self._stop.wait(interval):
                try:
                    self.renew_now()
                except Exception as error:
                    self._failure = error
                    return

        self._thread = Thread(target=renew_periodically, name="raven-library-lease", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def renew_now(self) -> None:
        with self._lock:
            self.assert_live()
            self._worker._renew(self._job_id, self._lease_fence)

    def assert_live(self) -> None:
        if self._failure is not None:
            raise LibraryConflict("library job lease renewal failed") from self._failure


class _IngestionTrace:
    """What one index/reindex attempt did, collected in process (M8.1).

    Built only while ingestion tracing is enabled.  It copies chunk text cut
    to the trace limit, never more, and is handed to the trace sink once the
    attempt ends -- completed or failed.  It writes nothing anywhere.
    """

    def __init__(self, job: ClaimedLibraryJob, context: ClaimedIndexContext) -> None:
        self._job = job
        self._context = context
        self._started_at = datetime.now(UTC)
        self._stages: list[StageTimingFact] = []
        self._chunks: tuple[IngestionChunkFact, ...] = ()
        self._chunk_count: int | None = None
        self._extracted_characters: int | None = None
        self._skipped_pages: tuple[tuple[int, str], ...] = ()
        self._source_page_count: int | None = None
        self._observation: ExtractionObservation | None = None

    def observed(self, observation: ExtractionObservation) -> None:
        """What the extraction itself noted: byte size, page count, OCR."""

        self._observation = observation

    def stage(self, name: str, started: datetime, ended: datetime, outcome: str = "success") -> None:
        self._stages.append(StageTimingFact(stage=name, started_at=started, ended_at=ended, outcome=outcome))

    def chunks(self, draft: object, chunks: list) -> None:
        text = getattr(draft, "extracted_text", None)
        self._extracted_characters = len(text) if isinstance(text, str) else None
        self._chunk_count = len(chunks)
        # M13 T12: what a tolerant (LMS) extraction left out, read back from
        # the manifest it just wrote: pages and closed reasons, never text.
        manifest = getattr(draft, "extraction_manifest", None)
        self._skipped_pages = manifest_skipped_pages(manifest)
        try:
            count = json.loads(manifest or "{}").get("source_page_count")
        except (TypeError, ValueError, AttributeError):
            count = None
        self._source_page_count = count if isinstance(count, int) and not isinstance(count, bool) else None
        self._chunks = tuple(
            IngestionChunkFact(
                index=chunk.index,
                text=chunk.text[:2_000],
                characters=len(chunk.text),
                token_count=getattr(chunk, "token_count", None),
                page=getattr(chunk, "page", None),
                pages=tuple(getattr(chunk, "pages", None) or ()),
            )
            for chunk in chunks[:MAX_INGESTION_CHUNK_SPANS]
        )

    def skipped(self, pages: tuple) -> None:
        """Pages a refused tolerant extraction had left out (``extraction_needs_review``)."""

        self._skipped_pages = tuple(
            (item.page, item.reason) for item in pages
            if isinstance(getattr(item, "page", None), int) and isinstance(getattr(item, "reason", None), str)
        )

    def record(self, *, outcome: str, failure_code: str | None) -> IngestionTraceRecord:
        context = self._context
        observed = self._observation or ExtractionObservation()
        return IngestionTraceRecord(
            job_id=self._job.id,
            kind=self._job.kind,
            resource_id=context.resource_id,
            version_id=context.version_id,
            scope=context.scope,
            owner_user_id=context.owner_user_id,
            index_profile=context.index_profile,
            source_kind=context.source_kind,
            source_name=context.source_name,
            source_media_type=context.source_media_type,
            traceparent=self._job.traceparent,
            attempts=self._job.attempts,
            started_at=self._started_at,
            completed_at=datetime.now(UTC),
            outcome=outcome,
            failure_code=failure_code,
            extracted_characters=self._extracted_characters,
            chunk_count=self._chunk_count,
            chunks=self._chunks,
            stages=tuple(self._stages),
            skipped_pages=self._skipped_pages,
            # The LMS manifest's count wins; an upload's comes from its loader.
            source_page_count=(
                self._source_page_count if self._source_page_count is not None else _count(observed.page_count)
            ),
            course_ref=context.course_ref,
            chapter_ref=context.chapter_ref,
            lesson_ref=context.lesson_ref,
            resource_title=context.trace_title or context.resource_title,
            upload_channel=_upload_channel(context),
            source_byte_size=_count(observed.source_byte_size),
            job_created_at=self._job.created_at,
            job_available_at=self._job.available_at,
            claimed_at=self._job.claimed_at,
            ocr_page_count=_count(observed.ocr_page_count),
            ocr_started_at=observed.ocr_started_at,
            ocr_ended_at=observed.ocr_ended_at,
        )


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _upload_channel(context: ClaimedIndexContext) -> str:
    """Who put this version in: the LMS sync, a student, or an admin."""

    if context.extraction_policy == "lms_tolerant":
        return "lms_sync"
    return "student_upload" if context.scope == "private" else "admin_upload"


class LibraryWorker:
    """Runs one durable job at a time against the isolated database only."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        pipeline: LibraryIndexPipeline,
        originals: LibraryOriginalStore,
        hybrid_qdrant: LibraryHybridQdrantStore,
        lease_seconds: int = 300,
        allowed_job_ids: frozenset[UUID] | None = None,
        allowed_cleanup_job_ids: frozenset[UUID] | None = None,
        trace_sink=None,
        lms_sync: LmsSyncService | None = None,
        lms_sync_interval_seconds: int | None = None,
        model_gate: ModelWaitGate | None = None,
        alert_sink: LmsSyncAlertSink | None = None,
        semantic_checkpoint_root: str | None = None,
    ) -> None:
        if not 1 <= lease_seconds <= 3_600:
            raise ValueError("RAVEN_LIBRARY_JOB_LEASE_SECONDS must be 1..3600")
        if lms_sync_interval_seconds is not None and lms_sync is None:
            raise ValueError("an LMS sync interval needs an LMS sync service")
        if allowed_job_ids is not None and (not isinstance(allowed_job_ids, frozenset) or len(allowed_job_ids) > 100 or any(type(value) is not UUID for value in allowed_job_ids)):
            raise ValueError("library job allowlist is invalid")
        if allowed_cleanup_job_ids is not None and (allowed_job_ids is not None or not isinstance(allowed_cleanup_job_ids, frozenset)
                or len(allowed_cleanup_job_ids) > 100 or any(type(value) is not UUID for value in allowed_cleanup_job_ids)):
            raise ValueError("library cleanup allowlist is invalid")
        self._allowed_cleanup_job_ids = allowed_cleanup_job_ids
        self._semantic_checkpoint_root = semantic_checkpoint_root
        self._allowed_job_ids = allowed_job_ids
        self._session_factory = session_factory
        self._pipeline = pipeline
        self._originals = originals
        self._hybrid_qdrant = hybrid_qdrant
        self._lease_seconds = lease_seconds
        # M8.1: ingestion traces.  The null sink (the default) collects nothing.
        self._trace_sink = trace_sink if trace_sink is not None else NULL_INGESTION_TRACE_SINK
        self._active_trace: _IngestionTrace | None = None
        # M13 T12: the LMS sync, when this worker runs it.
        self._lms_sync = lms_sync
        self._lms_sync_interval_seconds = lms_sync_interval_seconds
        self._lms_sync_started: datetime | None = None
        self._lms_sync_report: LmsSyncReport | None = None
        # Check cadence is independent of whether the worker claims business work;
        # the repository is asked at most once per ``_LMS_SYNC_CHECK_SECONDS``.
        self._next_lms_sync_check: float | None = None
        # 2026-11-04: while the GPU starts, claim nothing (``model_wait``).
        self._model_gate = model_gate if model_gate is not None else ModelWaitGate(probe=None)
        # C2: optional operator alert when an LMS sync fails (locked by default).
        self._alert_sink = alert_sink

    def _has_job_allowlist(self) -> bool:
        return self._allowed_job_ids is not None or getattr(self, "_allowed_cleanup_job_ids", None) is not None

    def _begin_ingestion_trace(self, job: ClaimedLibraryJob, context: object) -> None:
        self._active_trace = None
        if getattr(self._trace_sink, "enabled", False) is not True:
            return
        if job.kind in {"index", "reindex"} and isinstance(context, ClaimedIndexContext):
            try:
                self._active_trace = _IngestionTrace(job, context)
            except Exception:
                self._active_trace = None

    def _finish_ingestion_trace(self, *, outcome: str, failure_code: str | None = None) -> None:
        """Hand the finished attempt to the sink: one ``put_nowait``, never a raise."""

        trace, self._active_trace = self._active_trace, None
        if trace is None:
            return
        try:
            self._trace_sink.submit_ingestion(trace.record(outcome=outcome, failure_code=failure_code))
        except Exception:
            pass

    def _trace_stage(self, name: str, started: datetime, ended: datetime | None = None) -> None:
        trace = self._active_trace
        if trace is None:
            return
        try:
            trace.stage(name, started, ended or datetime.now(UTC))
        except Exception:
            pass

    def _ensure_periodic_lms_sync_due(self) -> None:
        # A restricted worker, including an empty allowlist, must never queue
        # global work. Repository interval/busy guards remain authoritative.
        if self._has_job_allowlist() or self._lms_sync is None or self._lms_sync_interval_seconds is None:
            return
        now = monotonic()
        if self._next_lms_sync_check is not None and now < self._next_lms_sync_check:
            return
        self._next_lms_sync_check = now + _LMS_SYNC_CHECK_SECONDS
        self._transaction(lambda repository: repository.ensure_periodic_lms_sync(
            interval_seconds=self._lms_sync_interval_seconds,
        ))

    def run_once(self) -> LibraryWorkerResult:
        try:
            if not self._model_gate.may_claim():
                return LibraryWorkerResult(job_id=None, outcome="waiting_for_model")
        except Exception as error:  # noqa: BLE001 - a failed probe never stops the worker
            SafeStageTimer.begin("model_readiness").fail(error)
            return LibraryWorkerResult(job_id=None, outcome="waiting_for_model")
        try:
            self._ensure_periodic_lms_sync_due()
            claimed = self._claim()
        except Exception as error:
            SafeStageTimer.begin("sql_transaction").fail(error)
            return LibraryWorkerResult(job_id=None, outcome="failed")
        if claimed is None:
            if self._has_job_allowlist():
                return LibraryWorkerResult(job_id=None, outcome="idle")
            try:
                self._transaction(
                    lambda repository: repository.reconcile_pending_resource_deletions(limit=8)
                )
            except Exception as error:
                SafeStageTimer.begin("sql_transaction").fail(error)
                return LibraryWorkerResult(job_id=None, outcome="failed")
            return LibraryWorkerResult(job_id=None, outcome="idle")
        job, context = claimed
        self._begin_ingestion_trace(job, context)
        with start_observability_span(
            "library_worker",
            traceparent=job.traceparent,
            request_id=job.request_id,
            job_id=str(job.id),
        ) as span:
            try:
                if job.kind in {"index", "reindex"}:
                    assert isinstance(context, ClaimedIndexContext)
                    self._run_index(context, trace_id=span.trace_id)
                elif job.kind == "cleanup":
                    assert isinstance(context, ClaimedCleanupContext)
                    self._run_cleanup(context, trace_id=span.trace_id)
                elif job.kind == LMS_SYNC_JOB_KIND and self._lms_sync is not None:
                    self._run_lms_sync(job)
                else:  # Core rejects this too; preserve an explicit worker boundary.
                    raise LibraryConflict("library job kind is unsupported")
            except LmsSyncError as error:
                # The bridge was unavailable (retried with backoff) or refused
                # the catalogue (fixed code; the next periodic sync retries).
                return self._failure_result(job, failure_code=error.code, retryable=error.retryable)
            except DocumentExtractionUnavailable:
                # Missing OCR/PPTX capability or an OCR command timeout is a
                # deployment condition. Retrying is safe after that condition
                # is repaired, and it is never misreported as a BGE outage.
                return self._failure_result(job, failure_code="extraction_unavailable", retryable=True)
            except DocumentExtractionRejected as error:
                # Unsafe, malformed, unsupported, or empty documents are
                # deterministic source failures and must not consume retries.
                # ``extraction_needs_review`` (an LMS file with too little
                # readable text, ق-K) is one of them: it waits for the LMS
                # content to change.
                if self._active_trace is not None and error.skipped_pages:
                    try:
                        self._active_trace.skipped(error.skipped_pages)
                    except Exception:
                        pass
                return self._failure_result(job, failure_code=error.code, retryable=False)
            except _CleanupUnavailable:
                # Qdrant deletion, original unlink, or a following durable
                # completion can be retried idempotently under the same
                # fenced job. A stale fence remains a non-mutating outcome.
                return self._failure_result(job, failure_code="cleanup_unavailable", retryable=True)
            except (LibraryConflict, LibraryNotFound, ValueError, OSError) as error:
                # A stale lease must never be converted into a competing mutation.
                # An LMS sync conflict (two imports racing on a new node) is
                # retried: the sync re-reads everything and is idempotent.
                # B4: a conflict's own code (``contracts.LibraryConflictCode``)
                # says why; anything else stays ``library_contract``.
                return self._failure_result(
                    job, failure_code=library_failure_code(error), retryable=job.kind == LMS_SYNC_JOB_KIND,
                )
            except (LibraryQdrantError, HybridQdrantError, ApiException, ResponseHandlingException):
                return self._failure_result(job, failure_code="qdrant_unavailable", retryable=True)
            except IngestionGatewayBackpressure:
                # Every refusal was a gateway-owned ``not-dispatched`` one, so
                # nothing reached the GPU for the batch that gave up.  Requeue
                # under core's backoff rather than fail ingestion.
                return self._failure_result(
                    job, failure_code="gateway_backpressure", retryable=True,
                    refund_attempt=self._model_gate.cold_start_seen(),
                )
            except (BGEProviderUnavailable, HybridEmbeddingUnavailable):
                # The model was cold or unreachable (502/503/504, a refused or
                # timed-out connection): the document is fine.  Give the
                # attempt back and wait for the GPU (owner, 2026-11-04).
                return self._failure_result(
                    job, failure_code="embedding_unavailable", retryable=True,
                    refund_attempt=self._model_gate.cold_start_seen(),
                )
            except (BGEProviderResponseError, HybridEmbeddingResponseError):
                return self._failure_result(job, failure_code="embedding_unavailable", retryable=True)
            except Exception:
                # A programming or third-party client exception must not kill the
                # supervisor and strand this fenced job in processing forever.
                return self._failure_result(job, failure_code="worker_failure", retryable=False)
        self._finish_ingestion_trace(outcome="completed")
        self._finish_lms_sync_trace(job, outcome="completed")
        if job.kind in {"index", "reindex"}:
            self._model_gate.model_proven_ready()
        return LibraryWorkerResult(job_id=str(job.id), outcome="completed", kind=job.kind)

    def _run_lms_sync(self, job: ClaimedLibraryJob) -> None:
        """Run one fenced LMS sync, then complete it under the same fence.

        The sync only reads the LMS and stages versions in short transactions
        of its own; the background heartbeat keeps the lease, and the service
        checks it between lessons, so a sync whose fence was lost stops early
        rather than racing a newer claim.
        """

        assert self._lms_sync is not None
        self._lms_sync_started = datetime.now(UTC)
        self._lms_sync_report = None
        with _LeaseHeartbeat(self, job_id=job.id, lease_fence=job.lease_fence) as lease:
            lease.renew_now()
            self._lms_sync_report = self._lms_sync.run(
                job.lms_sync_targets, heartbeat=lease.assert_live, options=job.lms_sync_options,
            )
            lease.assert_live()
            self._transaction(
                lambda repository: repository.complete_job(job_id=job.id, lease_fence=job.lease_fence)
            )

    def _finish_lms_sync_trace(self, job: ClaimedLibraryJob, *, outcome: str, failure_code: str | None = None) -> None:
        """Hand one LMS sync attempt's counts to the trace sink.  Never raises."""

        if job.kind != LMS_SYNC_JOB_KIND or self._lms_sync_started is None:
            return
        started, report = self._lms_sync_started, self._lms_sync_report
        self._lms_sync_started, self._lms_sync_report = None, None
        if getattr(self._trace_sink, "enabled", False) is not True:
            return
        try:
            record = LmsSyncTraceRecord(
                job_id=job.id, attempts=job.attempts, traceparent=job.traceparent,
                started_at=started, completed_at=datetime.now(UTC), outcome=outcome, failure_code=failure_code,
                **({} if report is None else {
                    "full": report.full, "catalogue_courses": report.catalogue_courses,
                    "catalogue_chapters": report.catalogue_chapters, "catalogue_lessons": report.catalogue_lessons,
                    "lessons_read": report.lessons_read, "staged": report.staged, "unchanged": report.unchanged,
                    "reindexed": report.reindexed, "withdrawn": report.withdrawn, "failed": report.failed,
                    "failure_codes": report.failure_codes,
                }),
            )
            self._trace_sink.submit_lms_sync(record)
        except Exception:
            pass

    def _run_index(self, context: ClaimedIndexContext, *, trace_id: str) -> None:
        with _LeaseHeartbeat(self, job_id=context.job_id, lease_fence=context.lease_fence) as lease:
            # Reset the full lease before potentially slow loader/provider I/O;
            # the background heartbeat keeps it current thereafter.
            lease.renew_now()
            extraction_started = datetime.now(UTC)
            # Tracing coverage: the loaders note byte size, page count and OCR
            # into an observation only while a trace is being collected.
            observing = observe_extraction() if self._active_trace is not None else nullcontext(None)
            with SafeStageTimer.begin("preparing", trace_id=trace_id, job_id=str(context.job_id), provider="qdrant"):
                with observing as observation:
                    if observation is not None and self._active_trace is not None:
                        self._active_trace.observed(observation)
                    if self._semantic_checkpoint_root:
                        from scr.stores.library.semantic_scope_lock import semantic_version_lock
                        with semantic_version_lock(self._semantic_checkpoint_root, context.version_id, create_root=True):
                            lease.renew_now()  # authoritative fence, checked after the filesystem lock
                            draft, chunks = self._pipeline.prepare(context)
                    else:
                        draft, chunks = self._pipeline.prepare(context)
            self._trace_stage("extraction", extraction_started)
            if self._active_trace is not None:
                try:
                    self._active_trace.chunks(draft, chunks)
                except Exception:
                    pass
            # A first extraction persists its immutable v2 manifest exactly
            # once. Reindex uses core's copied retained manifest verbatim.
            lease.assert_live()
            if context.extraction_manifest is None:
                self._transaction(
                    lambda repository: repository.record_extracted_text(
                        job_id=context.job_id,
                        lease_fence=context.lease_fence,
                        draft=draft,
                    )
                )
            with SafeStageTimer.begin(
                "indexing", trace_id=trace_id, job_id=str(context.job_id), provider="qdrant", chunk_count=len(chunks)
            ):
                self._pipeline.index(
                    context=context,
                    chunks=chunks,
                    extraction_manifest=draft.extraction_manifest or "",
                    heartbeat=lease.renew_now,
                    # Passed only while tracing, so a pipeline double without
                    # the keyword keeps working with tracing off.
                    **({"stage_observer": self._trace_stage} if self._active_trace is not None else {}),
                )
            publish_started = datetime.now(UTC)
            lease.assert_live()
            self._transaction(
                lambda repository: repository.verify_claimed_index(
                    job_id=context.job_id,
                    lease_fence=context.lease_fence,
                    indexed_text_digest=draft.text_digest,
                    index_profile=context.index_profile,
                )
            )
            if context.scope == "public" and context.original_relative_path is not None:
                # The DB proof is durable before removal.  A crash after unlink
                # retries from `extracted_text`, so it never refetches a URL or
                # requires an academic original that was already removed.
                lease.renew_now()
                self._originals.remove_verified_academic_original(context.original_relative_path)
                self._transaction(
                    lambda repository: repository.mark_claimed_academic_original_deleted(
                        job_id=context.job_id, lease_fence=context.lease_fence
                    )
                )
            lease.assert_live()
            self._transaction(
                lambda repository: repository.complete_job(
                    job_id=context.job_id,
                    lease_fence=context.lease_fence,
                    indexed_text_digest=draft.text_digest,
                    index_profile=context.index_profile,
                )
            )
            self._trace_stage("publish", publish_started)

    def _run_cleanup(self, context: ClaimedCleanupContext, *, trace_id: str) -> None:
        try:
            with _LeaseHeartbeat(self, job_id=context.job_id, lease_fence=context.lease_fence) as lease:
                if context.index_profile == HYBRID_INDEX_PROFILE:
                    collection = HYBRID_STUDENT_COLLECTION if context.scope == "private" else HYBRID_UNIVERSITY_COLLECTION
                    with SafeStageTimer.begin("indexing", trace_id=trace_id, job_id=str(context.job_id), provider="qdrant"):
                        self._hybrid_qdrant.delete_version(collection_name=collection, version_id=context.version_id)
                elif context.index_profile != DENSE_V1_HISTORICAL_PROFILE:
                    raise LibraryConflict("library cleanup profile is unsupported")
                # A historical dense-v1 version has no Qdrant points left: its
                # collections were removed (release track D1), so its cleanup
                # only finishes the database and original-file side below.
                lease.assert_live()
                if context.original_relative_path is not None:
                    self._originals.remove_authorized_cleanup_original(
                        relative_path=context.original_relative_path,
                        retention=context.original_retention,
                    )
                if self._semantic_checkpoint_root:
                    from scr.stores.library.semantic_checkpoint_cleanup import remove_semantic_checkpoint_scope
                    from scr.stores.library.semantic_scope_lock import semantic_version_lock
                    with semantic_version_lock(self._semantic_checkpoint_root, context.version_id):
                        lease.renew_now()  # verify this cleanup fence after waiting for the writer
                        remove_semantic_checkpoint_scope(root=self._semantic_checkpoint_root,
                            version_id=context.version_id, original_digest=context.original_digest)
                self._transaction(
                    lambda repository: repository.complete_job(
                        job_id=context.job_id,
                        lease_fence=context.lease_fence,
                    )
                )
                # A resource may have several version-cleanup jobs.  Completing
                # this one must commit even while a sibling is still pending;
                # the last completed cleanup finalizes the durable tombstone.
                try:
                    self._transaction(
                        lambda repository: repository.finalize_resource_deletion(
                            resource_id=context.resource_id
                        )
                    )
                except LibraryConflict:
                    pass
        except LibraryConflict:
            raise
        except (OSError, SQLAlchemyError, httpx.HTTPError, LibraryQdrantError, ApiException, ResponseHandlingException) as error:
            raise _CleanupUnavailable("library cleanup dependency is unavailable") from error

    def _gpu_claim_allowed(self) -> bool:
        """The proactive model-ready gate (C1): index jobs only against a fresh ``ready``.

        A fixture worker pinned to job ids skips it; cleanup and ``lms_sync``
        jobs never depend on it.
        """

        if self._has_job_allowlist():
            return True
        return self._model_gate.gpu_claim_allowed(
            lambda: bool(self._transaction(lambda repository: repository.due_gpu_job_exists(datetime.now(UTC))))
        )

    def _claim(self) -> tuple[ClaimedLibraryJob, ClaimedIndexContext | ClaimedCleanupContext | None] | None:
        ready = local_gpu_gate.local_gpu_ready() and self._gpu_claim_allowed()
        def claim(repository: LibraryRepository):
            options = {"include_lms_sync": True} if self._lms_sync is not None else {}
            if getattr(self, "_allowed_cleanup_job_ids", None) is not None:
                options["allowed_cleanup_job_ids"] = self._allowed_cleanup_job_ids
                options["include_index"] = False
                options["include_lms_sync"] = False
            if not ready:
                options["include_index"] = False
            job = repository.claim_next_job(lease_seconds=self._lease_seconds,
                allowed_job_ids=self._allowed_job_ids, **options)
            if job is None:
                return None
            if job.kind == LMS_SYNC_JOB_KIND and self._lms_sync is not None:
                return job, None
            if job.kind in {"index", "reindex"}:
                return job, repository.get_claimed_index_context(job_id=job.id, lease_fence=job.lease_fence)
            if job.kind == "cleanup":
                return job, repository.get_claimed_cleanup_context(job_id=job.id, lease_fence=job.lease_fence)
            raise LibraryConflict("library job kind is unsupported")

        return self._transaction(claim)

    def _renew(self, job_id, lease_fence: int) -> None:
        self._transaction(
            lambda repository: repository.renew_job_lease(
                job_id=job_id,
                lease_fence=lease_fence,
                lease_seconds=self._lease_seconds,
            )
        )

    def _failure_result(
        self, job: ClaimedLibraryJob, *, failure_code: str, retryable: bool, refund_attempt: bool = False,
    ) -> LibraryWorkerResult:
        self._finish_ingestion_trace(outcome="failed", failure_code=failure_code)
        self._finish_lms_sync_trace(job, outcome="failed", failure_code=failure_code)
        if job.kind == LMS_SYNC_JOB_KIND:
            _report_lms_sync_failed(job, failure_code=failure_code, retryable=retryable, alert=self._alert_sink)
        transition = self._fail(job, failure_code=failure_code, retryable=retryable, refund_attempt=refund_attempt)
        # A durable-store outage must not stop the supervisor. The current
        # fenced processing lease will expire and be reclaimed by core later;
        # classify only an explicit fence conflict as stale.
        outcome: Literal["failed", "stale"] = "stale" if transition is False else "failed"
        return LibraryWorkerResult(job_id=str(job.id), outcome=outcome, kind=job.kind)

    def _fail(
        self, job: ClaimedLibraryJob, *, failure_code: str, retryable: bool, refund_attempt: bool = False,
    ) -> bool | None:
        try:
            self._transaction(
                lambda repository: repository.fail_job(
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_code=failure_code,
                    retryable=retryable,
                    # Named only when given back, so the plain call keeps its shape.
                    **({"refund_attempt": True} if refund_attempt else {}),
                )
            )
        except LibraryConflict:
            return False
        except Exception:
            return None
        return True

    def _transaction(self, operation: Callable[[LibraryRepository], object]):
        session = self._session_factory()
        try:
            result = operation(LibraryRepository(session))
            session.commit()
            return result
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()


def _report_lms_sync_failed(
    job: ClaimedLibraryJob, *, failure_code: str, retryable: bool, alert: LmsSyncAlertSink | None = None,
) -> None:
    """``lms_sync_failed``: an error-level event an alert can match (C2).  Never raises.

    The job id, attempt and closed failure code only -- no content.
    """

    try:
        LOGGER.error(
            "lms_sync_failed job_id=%s attempt=%s failure_code=%s retryable=%s",
            job.id, job.attempts, failure_code, str(bool(retryable)).lower(),
        )
        log_metric("ingestion_failed", outcome="failure", error_code=failure_code, job_id=str(job.id))
    except Exception:  # noqa: BLE001 - telemetry never fails the worker
        pass
    if alert is not None:
        try:
            alert(failure_code)
        except Exception:  # noqa: BLE001 - an alert never fails the worker
            pass


def _configure_worker_observability() -> None:
    """Bind a fixed process identity before the first library metric is emitted."""

    configure_observability_identity(
        service_name="library-worker",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip(),
    )


def run_library_worker_from_environment(
    *, lms_sync_factory: Callable[..., tuple[LmsSyncService, int] | None] | None = None,
    model_probe: ModelReadinessProbe | None = None, alert_sink: LmsSyncAlertSink | None = None,
) -> None:
    """Run the isolated worker forever; no HTTP route starts this process.

    ``lms_sync_factory`` (M13 T12) is passed only by the composition root
    (``scr/integrations/lms_sync_app.py``), which owns the LMS reader: called
    with ``session_factory=`` and ``originals=``, it returns the sync service
    and the reconciliation interval, or ``None`` when the sync is disabled.
    ``python -m scr.stores.library.worker`` passes none and never syncs.
    """

    _configure_worker_observability()
    original_root_value = os.getenv("RAVEN_LIBRARY_ORIGINAL_ROOT", "").strip()
    if not original_root_value:
        raise RuntimeError("RAVEN_LIBRARY_ORIGINAL_ROOT is required")
    # M8.1: refuse a forbidden tracing configuration before any resource is
    # opened.  Disabled (the default) is the null sink; the factory is not called.
    trace_sink = ingestion_trace_sink_from_environment(exporter_factory=langsmith_trace_exporter_factory)
    original_root = Path(original_root_value).expanduser()
    runtime = LibraryWorkerRuntimeSettings.from_environment()
    originals = LibraryOriginalStore(original_root)
    # The library indexes only hybrid-v1 (release track D1), so the worker
    # refuses to start without the server-owned hybrid gate.
    require_library_hybrid_enabled()
    # D3: the Qdrant settings are read once, here, and passed to the store.
    hybrid_qdrant = LibraryHybridQdrantStore(settings=LibraryQdrantSettings.from_environment())
    # The durable worker permits a bounded cold BGE start.  This is separate
    # from interactive embedding callers, which keep their provider default.
    hybrid_http_client = build_library_embedding_http_client(runtime)
    hybrid_embedder = ModalBGEHybridEmbeddingProvider(http_client=hybrid_http_client)
    try:
        # Fail before provisioning or claiming durable work.  This constructs
        # and signs a local probe only; it does not contact Gateway or a
        # model.  A bad replay/key/site configuration must never consume a
        # one-attempt fixture job merely to discover it.
        hybrid_embedder.validate_configuration()
        hybrid_embedder = _PacedEmbedder(
            hybrid_embedder, minimum_interval_seconds=runtime.embedding_min_interval_seconds
        )
        # This process reads the chunking environment exactly once, here at its
        # entry point, and hands the frozen object down.  The ingestion module
        # below no longer reaches for os.getenv while building a graph.
        ingestion_graph = build_configured_library_ingestion_graph(
            hybrid_embedder=hybrid_embedder, embedding_timeout_seconds=runtime.embedding_timeout_seconds,
        )
        session_factory = create_session_factory(DatabaseSettings.from_environment())
        if getattr(trace_sink, "enabled", False):
            from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
            from scr.trace_writer_fence import TraceWriterFence
            trace_sink.set_retirement_fence(TraceWriterFence(
                RetirementWorkerBarrier(str(originals.root), session_factory), session_factory))
        lms_sync = None if lms_sync_factory is None else lms_sync_factory(
            session_factory=session_factory, originals=originals,
        )
        worker = LibraryWorker(
            session_factory=session_factory,
            originals=originals,
            hybrid_qdrant=hybrid_qdrant,
            pipeline=LibraryIndexPipeline(
                originals=originals,
                graph=ingestion_graph,
                hybrid_qdrant=hybrid_qdrant, hybrid_embedder=hybrid_embedder,
                hybrid_embedding_timeout_seconds=runtime.embedding_timeout_seconds,
            ),
            lease_seconds=runtime.lease_seconds,
            allowed_job_ids=runtime.allowed_job_ids,
            trace_sink=trace_sink,
            lms_sync=None if lms_sync is None else lms_sync[0],
            lms_sync_interval_seconds=None if lms_sync is None else lms_sync[1],
            model_gate=ModelWaitGate(probe=model_probe, settings=LibraryModelWaitSettings.from_environment()),
            alert_sink=alert_sink,
            semantic_checkpoint_root=os.getenv("RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT") or None,
        )
        hybrid_qdrant.provision()
        while True:
            result = worker.run_once()
            if result.outcome != "completed":
                # Back off both idle and failed database/provider polls. The
                # small bounded jitter prevents a set of restarted workers from
                # repeatedly colliding on the same unavailable dependency.
                delay = runtime.poll_seconds
                if result.outcome not in {"idle", "waiting_for_model"}:
                    delay = min(5.0, delay * 2)
                sleep(delay + uniform(0, min(0.25, delay * 0.1)))
    finally:
        trace_sink.close()
        hybrid_embedder.close()
        hybrid_http_client.close()
        hybrid_qdrant.close()


#: The one-shot argument the compose init service passes (see
#: ``infrastructure/raven_isolated/library.activate.compose.yml``).
PROVISION_QDRANT_ARGUMENT = "--provision-qdrant"


def provision_library_qdrant_from_environment(
    *,
    hybrid_store_factory: Callable[[], LibraryHybridQdrantStore] | None = None,
) -> None:
    """Provision the library Qdrant collections once, then exit.

    This is the deterministic boot step the API depends on.  Before it, only
    the worker's own startup created the payload indexes, so an API started
    before (or without) the worker refused every library request on its
    non-mutating ``verify_ready`` check (first-question receipt, 2026-10-11).

    The step is idempotent and non-destructive by construction: ``provision``
    creates only an absent collection or an absent payload index, validates
    everything that already exists, and has no delete, recreate or schema
    rewrite path.  It opens no database, embedder or model connection, so it
    spends nothing.  The API's own readiness check stays read-only; this is
    the only process in the boot order that writes Qdrant metadata, and it
    finishes before the API serves.
    """

    hybrid_qdrant = (
        hybrid_store_factory() if hybrid_store_factory is not None
        else LibraryHybridQdrantStore(settings=LibraryQdrantSettings.from_environment())
    )
    try:
        hybrid_qdrant.provision()
    finally:
        hybrid_qdrant.close()


def main(argv: list[str] | None = None) -> None:
    """Run the worker, or only the one-shot Qdrant provisioning step."""

    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == [PROVISION_QDRANT_ARGUMENT]:
        provision_library_qdrant_from_environment()
        return
    if arguments:
        raise SystemExit(f"usage: python -m scr.stores.library.worker [{PROVISION_QDRANT_ARGUMENT}]")
    run_library_worker_from_environment()


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    main()
