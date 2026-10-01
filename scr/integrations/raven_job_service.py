"""Durable Raven job acceptance and a separately-run, fenced dispatcher.

The FastAPI request path only records a verified bridge event.  The dispatcher
is intentionally started as its own process; no request-scoped background task
can be mistaken for durable work after an API restart.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
import os
import time
from functools import partial
from typing import Any, Awaitable, Callable, Iterator
from uuid import UUID, uuid4

import anyio

from scr.integrations.raven_job_contract import (
    RavenBridgeDeliveryClient,
    RavenDeliveryCallback,
    RavenDeliveryError,
    RavenDeliveryStaleSource,
    RavenDeliveryTerminal,
    RavenJobAccepted,
    RavenJobRequest,
    GatewayAdmissionRejected,
    canonical_question_digest,
    deterministic_generation_job_id,
    deterministic_job_id,
    deterministic_reply_id,
)
from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.access.backend_client import ChatMessage
from scr.stores.Orchestration.memory_store import ApprovedMemoryFact, PersistentChatMemory
from scr.integrations.streaming import RavenStreamEvent, RavenStreamPublisher
from scr.observability import current_correlation_context, log_metric, start_observability_span


LOGGER = logging.getLogger("raven.job_service")
# A summary covers the older transcript, but the immediate preceding turn is
# retained verbatim for follow-up fidelity. Token assembly remains the final
# bound on this four-message context window.
NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES = 4
# A crash after Raven receipt persistence can leave analytics unbound. This
# bounded repair is receipt-only and never calls the provider or callback.
NATIVE_RECEIPT_RECONCILE_SECONDS = 30.0
NATIVE_RECEIPT_RECONCILE_LIMIT = 16


class RavenJobServiceError(RuntimeError):
    """A safe, route-mappable failure while accepting a durable job."""


class RavenJobQueueFull(RavenJobServiceError):
    """The durable queue has reached an explicit administrator-set bound."""


class NativeRavenGenerationError(RavenJobServiceError):
    """A verified native context was unavailable before a Gateway request."""


class NativeRavenSourceStale(NativeRavenGenerationError):
    """The accepted source no longer matches authoritative Raven evidence."""


class NativeRavenHistoryUnavailable(NativeRavenGenerationError):
    """A transient trusted-history port outage before any provider dispatch."""


class NativeRavenSummaryCoverageDeferred(NativeRavenGenerationError):
    """A bounded history page cannot honestly advance a summary watermark."""


class _PreviewDeltaBuffer:
    """Coalesce relay deltas without ever back-pressuring paid generation."""

    _MAX_QUEUE = 32
    _MAX_BATCH_BYTES = 8_000
    _FLUSH_SECONDS = 0.05

    def __init__(self, dispatcher: "RavenJobDispatcher", job: Any) -> None:
        self._dispatcher = dispatcher
        self._job = job
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._MAX_QUEUE)
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self._unavailable = False
        self._dropped = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._drain())

    async def push(self, text: str) -> None:
        if self._stopped or self._unavailable or not isinstance(text, str) or not text:
            return
        try:
            self._queue.put_nowait(text)
        except asyncio.QueueFull:
            if not self._dropped:
                self._dropped = True
                LOGGER.warning("raven_stream_preview_dropped job_id=%s", self._job.id)

    async def close(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def _drain(self) -> None:
        carry: str | None = None
        try:
            while not self._stopped:
                if carry is None:
                    try:
                        first = await asyncio.wait_for(self._queue.get(), timeout=self._FLUSH_SECONDS)
                    except TimeoutError:
                        continue
                else:
                    first, carry = carry, None
                pieces = [first]
                size = len(first.encode("utf-8"))
                while not self._queue.empty():
                    candidate = self._queue.get_nowait()
                    candidate_size = len(candidate.encode("utf-8"))
                    if size + candidate_size > self._MAX_BATCH_BYTES and pieces:
                        # Keep carry ahead of later queued pieces. Re-enqueueing
                        # would reorder text under a full producer queue.
                        carry = candidate
                        break
                    pieces.append(candidate)
                    size += candidate_size
                published = await self._dispatcher._publish_job_preview(
                    self._job, "delta", text="".join(pieces), state="generating"
                )
                if not published:
                    self._unavailable = True
        except asyncio.CancelledError:
            raise


@dataclass(frozen=True)
class RavenJobRuntimeSettings:
    """Bounds for the worker process, deliberately below the gateway's limits."""

    generation_lease_seconds: float = 460.0
    delivery_lease_seconds: float = 45.0
    polling_seconds: float = 0.25
    concurrency: int = 2
    known_rejection_delay_seconds: float = 2.0
    max_provider_rejections: int = 3
    max_pre_dispatch_elapsed_seconds: float = 900.0
    delivery_retry_delay_seconds: float = 2.0
    global_queue_limit: int = 120
    owner_queue_limit: int = 8

    @classmethod
    def from_environment(cls) -> "RavenJobRuntimeSettings":
        active = cls(
            generation_lease_seconds=_positive_float("RAVEN_JOB_GENERATION_LEASE_SECONDS", "460"),
            delivery_lease_seconds=_positive_float("RAVEN_JOB_DELIVERY_LEASE_SECONDS", "45"),
            polling_seconds=_positive_float("RAVEN_JOB_POLLING_SECONDS", "0.25"),
            concurrency=_positive_int("RAVEN_JOB_DISPATCH_CONCURRENCY", "2"),
            known_rejection_delay_seconds=_positive_float("RAVEN_JOB_KNOWN_REJECTION_DELAY_SECONDS", "2"),
            max_provider_rejections=_positive_int("RAVEN_JOB_MAX_PROVIDER_REJECTIONS", "3"),
            max_pre_dispatch_elapsed_seconds=_positive_float(
                "RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS", "900"
            ),
            delivery_retry_delay_seconds=_positive_float("RAVEN_JOB_DELIVERY_RETRY_DELAY_SECONDS", "2"),
            global_queue_limit=_positive_int("RAVEN_JOB_GLOBAL_QUEUE_LIMIT", "120"),
            owner_queue_limit=_positive_int("RAVEN_JOB_OWNER_QUEUE_LIMIT", "8"),
        )
        if active.concurrency > 2:
            raise ValueError("RAVEN_JOB_DISPATCH_CONCURRENCY must not exceed 2")
        if not 5 < active.generation_lease_seconds <= 3_600:
            raise ValueError("RAVEN_JOB_GENERATION_LEASE_SECONDS must be greater than 5 and at most 3600")
        if active.max_provider_rejections > 10:
            raise ValueError("RAVEN_JOB_MAX_PROVIDER_REJECTIONS must not exceed 10")
        if not 30 <= active.max_pre_dispatch_elapsed_seconds <= 3_600:
            raise ValueError("RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS must be between 30 and 3600")
        return active


class RavenJobService:
    """Accept bridge-authorized work in one short SQL transaction."""

    def __init__(
        self,
        *,
        session_factory: Any,
        adapter: Any,
        global_queue_limit: int,
        owner_queue_limit: int,
        acceptor_factory: Callable[[], Any] | None = None,
        native_acceptor_factory: Callable[[], Any] | None = None,
        native_state_store_factory: Callable[[], Any] | None = None,
        stream_publisher: RavenStreamPublisher | None = None,
    ) -> None:
        if global_queue_limit <= 0 or owner_queue_limit <= 0:
            raise ValueError("durable job queue limits must be positive")
        self._session_factory = session_factory
        self._adapter = adapter
        self._global_queue_limit = global_queue_limit
        self._owner_queue_limit = owner_queue_limit
        self._acceptor_factory = acceptor_factory
        self._native_acceptor_factory = native_acceptor_factory
        self._native_state_store_factory = native_state_store_factory
        self._stream_publisher = stream_publisher

    async def accept_verified_raven_source(self, source: Any) -> RavenJobAccepted:
        """Accept only a source already proven by the native Raven adapter.

        This is intentionally unavailable until an explicitly injected native
        ledger store is present. It must never silently recreate the legacy
        Chat/Message projection from a native source.
        """
        from scr.integrations.raven_native_source import VerifiedRavenSource

        if not isinstance(source, VerifiedRavenSource):
            raise RavenJobServiceError("invalid_native_source")
        if source.site != self._adapter.site or source.role != "user":
            raise RavenJobServiceError("native_source_denied")
        if self._native_acceptor_factory is None:
            raise RavenJobServiceError("native_source_not_enabled")
        job_id = deterministic_job_id(
            source.site, source.conversation_channel_id, source.message_id, source.source_revision
        )
        reply_intent = deterministic_reply_id(
            source.site, source.conversation_channel_id, source.message_id, source.source_revision
        )
        access = StudentAccessContext(user_id=source.owner_user_id, role="student", course_offering_ids=())
        ambient = current_correlation_context()
        request_id = _server_request_id(ambient.get("request_id"))

        def accept_native() -> Any:
            self._native_state_store().ensure_state(source=source)
            return self._native_acceptor_factory().accept_native_answer(
                access=access,
                job_id=job_id,
                site=source.site,
                channel_id=source.conversation_channel_id,
                question_message_id=source.message_id,
                source_revision=source.source_revision,
                question=source.content,
                question_digest=source.question_digest,
                # This remains NULL until Raven's callback has committed a
                # real Message.name. `reply_intent` is transport-only.
                raven_reply_message_id=None,
                global_queue_limit=self._global_queue_limit,
                owner_queue_limit=self._owner_queue_limit,
                request_id=request_id,
                trace_id=acceptance_span.trace_id,
                traceparent=acceptance_span.traceparent,
            )

        # The accepted child span, rather than a caller-provided header, is
        # the durable remote parent for dispatcher attempts after a restart.
        with start_observability_span(
            "job_accept",
            traceparent=ambient.get("traceparent"),
            request_id=request_id,
            job_id=str(job_id),
        ) as acceptance_span:
            accepted = await anyio.to_thread.run_sync(accept_native)
        if getattr(accepted, "id", None) != job_id or not isinstance(getattr(accepted, "state", None), str):
            raise RavenJobServiceError("native_acceptance_invalid")
        await self._publish_preview(
            RavenStreamEvent(
                type="snapshot",
                seq=0,
                job_id=job_id,
                site=source.site,
                owner_user_id=access.user_id,
                channel_id=source.conversation_channel_id,
                question_message_id=source.message_id,
                source_revision=source.source_revision,
                question_digest=source.question_digest,
                # This is a requested idempotent insert name only.  The
                # durable native receipt remains null until bridge callback.
                reply_message_id=reply_intent,
                state=accepted.state,
            )
        )
        return RavenJobAccepted(
            job_id=job_id, reply_message_id=reply_intent, status=accepted.state,
            source_revision=source.source_revision,
        )

    def _native_state_store(self) -> Any:
        if self._native_state_store_factory is not None:
            return self._native_state_store_factory()
        return NativeRavenConversationStateStore(self._session_factory)

    async def accept_answer(self, payload: RavenJobRequest) -> RavenJobAccepted:
        """Persist before returning 202; repeat source events preserve one identity."""

        accepted_started = time.monotonic()
        channel_id = payload.channel_id.strip()
        question_message_id = payload.question_message_id.strip()
        site = self._adapter.site
        job_id = deterministic_job_id(site, channel_id, question_message_id)
        reply_message_id = deterministic_reply_id(site, channel_id, question_message_id)
        access = StudentAccessContext(user_id=payload.owner_user_id.strip(), role="student", course_offering_ids=())
        chat_id = self._adapter.chat_id_for_channel(channel_id)

        def accept() -> tuple[UUID, str]:
            try:
                # The coordinator owns one MariaDB connection, its advisory
                # locks, and the commit boundary. Do not wrap it in another
                # session: releasing a lock before this commit would defeat
                # the strict queue bound.
                job = self._acceptor().accept_answer(
                    access=access,
                    job_id=job_id,
                    site=site,
                    channel_id=channel_id,
                    question_message_id=question_message_id,
                    question=payload.question,
                    chat_id=chat_id,
                    reply_message_id=reply_message_id,
                    global_queue_limit=self._global_queue_limit,
                    owner_queue_limit=self._owner_queue_limit,
                )
                return job.id, job.state
            except Exception as error:
                # Keep route details opaque without leaking database text.
                if type(error).__name__ == "JobConflict":
                    raise RavenJobServiceError("job_conflict") from error
                if type(error).__name__ == "JobQueueFull":
                    raise RavenJobQueueFull("job_queue_full") from error
                raise

        job_id_result, state = await anyio.to_thread.run_sync(accept)
        _stage_timing(job_id_result, "accept", accepted_started)
        # Registration makes the accepted job discoverable to the trusted
        # site relay. Redis is preview-only: a transient failure never turns a
        # committed 202 into an error or causes a second acceptance attempt.
        await self._publish_preview(
            RavenStreamEvent(
                type="snapshot",
                seq=0,
                job_id=job_id_result,
                site=site,
                owner_user_id=access.user_id,
                channel_id=channel_id,
                question_message_id=question_message_id,
                source_revision=0,
                question_digest=canonical_question_digest(payload.question),
                reply_message_id=reply_message_id,
                state=state,
            )
        )
        return RavenJobAccepted(job_id=job_id_result, reply_message_id=reply_message_id, status=state)

    async def _publish_preview(self, event: RavenStreamEvent) -> None:
        if self._stream_publisher is None:
            return
        try:
            await self._stream_publisher.publish(event)
        except Exception as error:
            LOGGER.warning("raven_stream_preview_unavailable stage=accept error_type=%s", type(error).__name__)

    def _acceptor(self) -> Any:
        if self._acceptor_factory is not None:
            return self._acceptor_factory()
        from scr.DB.crud.jobs import RagChatJobAcceptanceCoordinator

        return RagChatJobAcceptanceCoordinator(self._session_factory)


class NativeRavenConversationStateStore:
    """Short-transaction initialization of the typed state row for a native conversation."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def ensure_state(self, *, source: Any) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository
        from scr.integrations.raven_native_source import deterministic_native_conversation_state_id

        access = StudentAccessContext(user_id=source.owner_user_id, role="student", course_offering_ids=())
        with self._session_factory() as session:
            with session.begin():
                ChatMemoryRepository(session).ensure_native_conversation_state(
                    access=access,
                    state_id=deterministic_native_conversation_state_id(source.site, source.conversation_channel_id),
                    site=source.site,
                    channel_id=source.conversation_channel_id,
                    # AI threads have no native display title.  A real Raven
                    # title stays authoritative outside this state record.
                    enable_default_title=source.source_title is None,
                )


def _native_recent_history_after_summary_watermark(
    history: tuple[Any, ...], *, watermark_index: int, recent_limit: int
) -> tuple[Any, ...]:
    """Keep a bounded verified turn window when a summary covers its prefix.

    The current question is intentionally excluded by the caller.  The
    watermark itself is an assistant reply, so retaining records through it
    preserves the immediately preceding user/assistant turn for a follow-up.
    """

    if not isinstance(watermark_index, int) or not isinstance(recent_limit, int) or recent_limit < 1:
        raise ValueError("native summary history bounds are invalid")
    if not 0 <= watermark_index < len(history):
        raise ValueError("native summary watermark is outside history")
    return history[max(0, watermark_index + 1 - recent_limit) :]


class NativeRavenJobGenerationHandler:
    """Generate a native-only answer from resolver-proven Raven history.

    This is composed only into the explicitly native dispatcher.  It has no
    projection UUID fallback: the Raven history port proves the exact source
    message before an audit row or Gateway request, and the native job store
    owns the fenced answer write afterwards.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        chat_service: Any,
        history_provider: Any,
        native_store_factory: Callable[[], Any],
        repository_factory: Callable[[Any], Any] | None = None,
        on_delta: Callable[[Any, str], Awaitable[None]] | None = None,
        max_provider_rejections: int = 3,
        max_pre_dispatch_elapsed_seconds: float = 900.0,
    ) -> None:
        self._session_factory = session_factory
        self._chat = chat_service
        self._history = history_provider
        self._native_store_factory = native_store_factory
        self._repository_factory = repository_factory
        self._on_delta = on_delta
        if type(max_provider_rejections) is not int or not 1 <= max_provider_rejections <= 10:
            raise ValueError("max_provider_rejections must be an integer from 1 through 10")
        if not isinstance(max_pre_dispatch_elapsed_seconds, (int, float)) or not 30 <= max_pre_dispatch_elapsed_seconds <= 3_600:
            raise ValueError("max_pre_dispatch_elapsed_seconds must be between 30 and 3600")
        self._max_provider_rejections = max_provider_rejections
        self._max_pre_dispatch_elapsed_seconds = float(max_pre_dispatch_elapsed_seconds)
        self._preview_dispatcher: RavenJobDispatcher | None = None

    def attach_preview_dispatcher(self, dispatcher: "RavenJobDispatcher") -> None:
        """Attach bounded preview publication to an explicitly native worker.

        The handler remains useful in isolated tests without Redis.  Runtime
        composition attaches exactly its owning dispatcher, whose coalescer
        keeps token callbacks off the Gateway critical path.
        """

        if self._preview_dispatcher is not None and self._preview_dispatcher is not dispatcher:
            raise ValueError("native preview handler is already attached")
        self._preview_dispatcher = dispatcher

    def _preview(self, job: Any, event_type: str, *, text: str | None = None, state: str | None = None) -> None:
        if self._preview_dispatcher is not None:
            self._preview_dispatcher._schedule_job_preview(job, event_type, text=text, state=state)

    async def __call__(self, job: Any) -> None:
        if job.chat_id is not None:
            raise NativeRavenGenerationError("invalid native answer job")
        if job.kind == "answer":
            await self._generate_answer(job)
            return
        if job.kind in {"title", "summary"}:
            await self._generate_auxiliary(job)
            return
        raise NativeRavenGenerationError("invalid native generation job")

    async def _generate_answer(self, job: Any) -> None:
        if not job.question or not job.question_digest:
            raise NativeRavenGenerationError("invalid native answer job")
        from scr.integrations.raven_chat_service import (
            AnalyticsCaptureUnavailable,
            ModelOutputIncompleteError,
        )
        from scr.integrations.raven_native_source import VerifiedRavenSource
        from scr.stores.Orchestration.memory_store import ApprovedMemoryFact, PersistentChatMemory

        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        stage = "native_reconcile"
        stage_started = time.monotonic()
        run_id: UUID | None = None
        if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
            _stage_timing(job.id, stage, stage_started, outcome="reconciled")
            return
        lease = await self._chat._leases.acquire(
            key=f"raven-chat:{job.site}:{job.channel_id}",
            lease_seconds=self._chat._settings.request_timeout_seconds + 10,
        )
        if lease is None:
            await self._reschedule_pre_dispatch(
                job,
                delay_seconds=1,
                failure_kind="channel_busy",
            )
            return
        generation_started = False
        delta_buffer: _PreviewDeltaBuffer | None = None
        try:
            stage = "native_history"
            stage_started = time.monotonic()
            sources = await anyio.to_thread.run_sync(
                partial(
                    self._history.history_through_source,
                    access=access,
                    channel_id=job.channel_id,
                    message_id=job.question_message_id,
                    limit=self._chat._settings.history_limit,
                    expected_final_role="user",
                )
            )
            source = self._validate_native_history(
                sources,
                access=access,
                job=job,
                expected_message_id=job.question_message_id,
                expected_role="user",
                expected_content=job.question,
                expected_digest=job.question_digest,
                expected_source_revision=getattr(job, "source_revision", 0),
            )
            superseded_reply_ids = await self._superseded_native_reply_message_ids(
                access=access,
                job=job,
            )
            if superseded_reply_ids:
                # Keep the current source intact and preserve old Raven rows
                # for history/reload.  Only exclude replies known to belong to
                # older revisions of this exact edited source from this new
                # model prompt.
                sources = tuple(
                    item
                    for item in sources
                    if item is source or item.message_id not in superseded_reply_ids
                )
            _stage_timing(job.id, stage, stage_started)
            stage = "native_memory_load"
            stage_started = time.monotonic()
            memory = await anyio.to_thread.run_sync(
                partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
            )
            memory = await self._invalidate_derived_summary_for_revised_source(
                access=access,
                job=job,
                source=source,
                memory=memory,
                lease=lease,
            )
            _stage_timing(job.id, stage, stage_started)
            stage = "native_memory_assemble"
            stage_started = time.monotonic()
            summary = memory.summary
            history = sources[:-1]
            if summary is not None:
                if memory.summary_watermark_message_id is None:
                    raise NativeRavenSourceStale("native summary has no verified watermark")
                watermark = await self._resolve_native_watermark(
                    access=access,
                    channel_id=job.channel_id,
                    message_id=memory.summary_watermark_message_id,
                    source=source,
                )
                watermark_index = next((index for index, item in enumerate(history) if item.message_id == watermark.message_id), None)
                if watermark_index is not None:
                    history = _native_recent_history_after_summary_watermark(
                        history,
                        watermark_index=watermark_index,
                        recent_limit=NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES,
                    )
                elif history and watermark.message_created_at < history[0].message_created_at:
                    # The verified watermark predates this bounded page, so
                    # every returned row is newer and remains prompt context.
                    pass
                else:
                    raise NativeRavenSourceStale("native summary watermark is not in verified history")
            persistent = PersistentChatMemory(
                summary=summary,
                # The final trusted user source becomes ``question`` below;
                # including it in recent history would duplicate it.
                recent_messages=tuple(ChatMessage(role=item.role, content=item.content) for item in history),
                approved_facts=tuple(ApprovedMemoryFact(id=str(item.id), kind=item.kind, content=item.content) for item in memory.facts),
                question=source.content,
            )
            assembled = self._chat._memory.assemble_with_metadata(access=access, persistent=persistent)
            _stage_timing(job.id, stage, stage_started)
            invocation = ModelInvocation(
                run_id=uuid4(),
                chat_id=None,
                native_ref=RavenMessageRef(
                    owner_user_id=source.owner_user_id,
                    site=source.site,
                    channel_id=source.conversation_channel_id,
                    message_id=source.message_id,
                ),
                native_source_revision=source.source_revision,
                kind="answer",
                configured_model=self._chat._settings.medmo_model,
                owner=access,
                logical_request_id=str(job.id),
                prompt_version="raven-native-answer-v1",
            )
            run_id = invocation.run_id
            await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
            generation_started = True
            if self._preview_dispatcher is not None and self._preview_dispatcher._stream_publisher is not None:
                self._preview(job, "started", state="generating")
                delta_buffer = _PreviewDeltaBuffer(self._preview_dispatcher, job)
                delta_buffer.start()
            started = time.monotonic()
            stage = "native_model_call"
            stage_started = started
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="started")
            callback = (
                delta_buffer.push
                if delta_buffer is not None
                else partial(self._on_delta, job)
                if self._on_delta is not None
                else None
            )
            first_delta_observed = False

            async def timed_delta(text: str) -> None:
                nonlocal first_delta_observed
                if not first_delta_observed:
                    first_delta_observed = True
                    _stage_timing(job.id, "native_first_delta", stage_started, run_id=run_id, outcome="observed")
                if callback is not None:
                    await callback(text)

            outcome = await _generate_with_telemetry(
                self._chat._llm,
                user_id=access.user_id,
                chat_id=None,
                messages=assembled.messages,
                invocation=invocation,
                on_delta=timed_delta if callback is not None else None,
            )
            _stage_timing(job.id, stage, stage_started, run_id=run_id)
            answer, _ = _answer_fields(outcome)
            if not answer.strip() or len(answer.encode("utf-8")) > 60_000:
                if delta_buffer is not None:
                    await delta_buffer.close()
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_model_answer"
                )
                self._preview(job, "uncertain", state="uncertain")
                return
            await lease.assert_held()
            stage = "native_persist"
            stage_started = time.monotonic()
            await self._native_call(
                "persist_native_answer_if_fenced",
                job_id=job.id,
                lease_fence=job.lease_fence,
                access=access,
                content=answer,
            )
            _stage_timing(job.id, stage, stage_started, run_id=run_id)
            if delta_buffer is not None:
                await delta_buffer.close()
            self._preview(job, "generation_finished", text=answer, state="answered")
            if assembled.used_fact_ids:
                await anyio.to_thread.run_sync(
                    partial(self._touch_native_facts, access=access, fact_ids=assembled.used_fact_ids)
                )
        except GatewayAdmissionRejected:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            exhausted = await self._reschedule_known_rejection(
                job,
                delay_seconds=1,
                failure_kind="gateway_admission_rejected",
                counts_as_provider_rejection=True,
            )
            if not exhausted:
                self._preview(job, "snapshot", state="pending")
        except AnalyticsCaptureUnavailable:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            exhausted = await self._reschedule_known_rejection(
                job,
                delay_seconds=1,
                failure_kind="analytics_unavailable",
                counts_as_provider_rejection=False,
            )
            if not exhausted:
                self._preview(job, "snapshot", state="pending")
        except ModelOutputIncompleteError:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            await self._repo_call(
                "fail_generation_terminal",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind="incomplete_provider_output",
            )
            self._preview(job, "failed", state="failed")
        except RavenNativeSourceUnavailable as error:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=error.retry_after_seconds,
                    failure_kind="native_history_unavailable",
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except (NativeRavenSourceStale, RavenNativeSourceDenied):
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_source_stale"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence, failure_kind="native_source_stale"
                )
                self._preview(job, "failed", state="stale")
        except NativeRavenHistoryUnavailable:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=1,
                    failure_kind="native_history_unavailable",
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except asyncio.CancelledError:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="cancelled")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                with suppress(Exception):
                    await self._repo_call(
                        "mark_ambiguous_failure",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind="cancelled",
                    )
                    self._preview(job, "uncertain", state="uncertain")
            raise
        except Exception as error:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_kind=_safe_failure_kind(error),
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=1,
                    failure_kind=_safe_failure_kind(error),
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        finally:
            if delta_buffer is not None:
                with suppress(Exception):
                    await delta_buffer.close()
            await lease.release()

    async def _native_call(self, method: str, **kwargs: Any) -> Any:
        operation = getattr(self._native_store_factory(), method, None)
        if not callable(operation):
            raise NativeRavenGenerationError("native job store operation is unavailable")
        return await anyio.to_thread.run_sync(partial(operation, **kwargs))

    async def _superseded_native_reply_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Use the native ledger when available; compatibility fakes omit it."""

        operation = getattr(self._native_store_factory(), "superseded_native_reply_message_ids", None)
        if not callable(operation):
            return frozenset()
        result = await anyio.to_thread.run_sync(
            partial(
                operation,
                access=access,
                site=job.site,
                channel_id=job.channel_id,
                question_message_id=job.question_message_id,
                source_revision=getattr(job, "source_revision", 0),
            )
        )
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native revised-source binding is invalid")
        return result

    async def _invalidate_derived_summary_for_revised_source(
        self,
        *,
        access: StudentAccessContext,
        job: Any,
        source: Any,
        memory: Any,
        lease: Any,
    ) -> Any:
        """Clear only derived state before using a mutable source revision.

        Raven keeps a message's original timestamp when the student edits its
        text.  A legitimate assistant watermark from an earlier revision can
        therefore be newer than the current source.  That derived summary is
        unsafe for the new prompt, while immutable history, facts, and title
        state remain valid and must be preserved.
        """

        if getattr(source, "source_revision", 0) <= 1:
            return memory
        if memory.summary is None and memory.summary_watermark_message_id is None:
            return memory

        # Source/digest validation has already succeeded and this lease
        # serializes native generation for the conversation.  The DB fence
        # still prevents an older worker from erasing a newer summary.
        await lease.assert_held()
        cleared = await self._native_call(
            "invalidate_native_summary_if_fenced",
            access=access,
            site=job.site,
            channel_id=job.channel_id,
            expected_version=getattr(memory, "summary_version", 0) or 0,
            expected_watermark_message_id=memory.summary_watermark_message_id,
        )
        refreshed = await anyio.to_thread.run_sync(
            partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
        )
        if not cleared and (
            refreshed.summary is not None
            or refreshed.summary_watermark_message_id is not None
        ):
            # A writer won the fence.  Reloading avoids a destructive retry;
            # refusing this prompt avoids consuming unverified derived state.
            raise NativeRavenSourceStale("native derived summary changed during source revision")
        return refreshed

    async def _reschedule_pre_dispatch(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool = False,
    ) -> bool:
        """Return whether a bounded pre-dispatch retry became terminal."""

        from scr.DB.crud.jobs import PreDispatchRescheduleResult

        result = await self._repo_call(
            "reschedule_pre_dispatch",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._preview(job, "failed", state="failed")
            return True
        return False

    async def _reschedule_known_rejection(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
    ) -> bool:
        """Record a definite no-dispatch outcome without retrying past policy."""

        from scr.DB.crud.jobs import PreDispatchRescheduleResult

        result = await self._repo_call(
            "reschedule_known_rejection",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._preview(job, "failed", state="failed")
            return True
        return False

    async def _generate_auxiliary(self, job: Any) -> None:
        """Run native title/summary work under the same native-only fence.

        Summary work is accepted only after delivery receipt, so its terminal
        Raven assistant message is authoritative.  These calls never touch a
        projection Chat or Message row.
        """
        from scr.integrations.raven_chat_service import (
            _complete_metadata_with_telemetry,
            select_summary_records,
            summarize_records_with_telemetry,
        )
        from scr.integrations.raven_native_source import VerifiedRavenSource

        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        lease = await self._chat._leases.acquire(
            key=f"raven-chat:{job.site}:{job.channel_id}",
            lease_seconds=self._chat._settings.request_timeout_seconds + 10,
        )
        if lease is None:
            await self._reschedule_pre_dispatch(
                job, delay_seconds=1, failure_kind="channel_busy"
            )
            return
        started = False
        try:
            if job.kind == "title":
                if not isinstance(job.question, str) or not _is_meaningful_question(job.question):
                    await self._native_call("complete_native_title_if_fenced", job_id=job.id, lease_fence=job.lease_fence, access=access, title=None)
                    return
                source = await self._assert_current_native_question(
                    access=access,
                    job=job,
                    expected_content=job.question,
                    expected_digest=getattr(job, "question_digest", None),
                )
                await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                started = True
                invocation = ModelInvocation(
                    run_id=uuid4(), chat_id=None,
                    native_ref=RavenMessageRef(owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, message_id=source.message_id),
                    native_source_revision=getattr(job, "source_revision", 0),
                    kind="title", configured_model=self._chat._settings.medmo_model, owner=access,
                    logical_request_id=str(job.id), prompt_version="raven-native-title-v1",
                )
                title = await _complete_metadata_with_telemetry(
                    self._chat._llm,
                    messages=[
                        ChatMessage(role="system", content="Write a concise title of at most ten words for this conversation."),
                        ChatMessage(role="user", content=job.question),
                    ],
                    max_tokens=32,
                    invocation=invocation,
                )
                await self._assert_current_native_question(
                    access=access,
                    job=job,
                    expected_content=job.question,
                    expected_digest=getattr(job, "question_digest", None),
                )
                await lease.assert_held()
                await self._native_call(
                    "complete_native_title_if_fenced", job_id=job.id, lease_fence=job.lease_fence,
                    access=access, title=_normalize_title(title),
                )
                return
            if job.kind != "summary":
                raise NativeRavenGenerationError("invalid native auxiliary job")
            answer_job_id = deterministic_job_id(
                job.site,
                job.channel_id,
                job.question_message_id,
                getattr(job, "source_revision", 0),
            )
            context = await self._native_call("load_native_answer_context", job_id=answer_job_id)
            if context is None:
                raise NativeRavenSourceStale("native summary lacks a delivered answer receipt")
            # The summary intent belongs to the answered question revision.
            # Its callback-confirmed assistant reply is a separate native row
            # and normally carries revision zero, so compare revision here
            # through the durable answer context rather than against that
            # assistant message.
            if (
                context.owner_user_id != access.user_id
                or context.site != job.site
                or context.channel_id != job.channel_id
                or context.question_message_id != job.question_message_id
                or context.source_revision != getattr(job, "source_revision", 0)
            ):
                raise NativeRavenSourceStale("native summary answer context does not bind this source revision")
            # Re-resolve the triggering user source before starting a paid
            # summary.  A revision can advance after the answer callback but
            # before this auxiliary job is claimed; summarizing that old
            # answer beside the edited question would create misleading state.
            current_source = await self._assert_current_native_question(
                access=access,
                job=job,
                expected_content=context.question,
                expected_digest=getattr(job, "question_digest", None),
            )
            terminal = await self._history_source(
                access=access, job=job, message_id=context.raven_reply_message_id, expected_role="assistant"
            )
            sources = await anyio.to_thread.run_sync(
                partial(self._history.history_through_source, access=access, channel_id=job.channel_id,
                        message_id=terminal.message_id, limit=self._chat._settings.history_limit,
                        expected_final_role="assistant")
            )
            self._validate_native_history(
                sources,
                access=access,
                job=job,
                expected_message_id=terminal.message_id,
                expected_role="assistant",
            )
            memory = await anyio.to_thread.run_sync(
                partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
            )
            records = list(sources)
            has_more_before = bool(getattr(sources, "has_more_before", False))
            superseded_reply_ids = await self._superseded_native_reply_message_ids(
                access=access,
                job=job,
            )
            if superseded_reply_ids:
                # The old reply remains durable Raven history, but is not
                # evidence for a summary of this edited source revision.
                # Keep the callback-confirmed terminal reply defensively.
                records = [
                    item
                    for item in records
                    if item is terminal or item.message_id not in superseded_reply_ids
                ]
            rebuild_from_raw_history = current_source.source_revision > 1
            if rebuild_from_raw_history:
                if memory.summary_watermark_message_id is not None:
                    watermark = await self._history_source(
                        access=access,
                        job=job,
                        message_id=memory.summary_watermark_message_id,
                        expected_role="assistant",
                    )
                    if watermark.assigned_bot_id != terminal.assigned_bot_id:
                        raise NativeRavenSourceStale("native summary watermark is not an owned assistant reply")
                    if watermark.message_created_at > terminal.message_created_at:
                        # An older auxiliary job must never replace a newer
                        # derived state.  It can be superseded safely because
                        # the later answer owns the current summary frontier.
                        raise NativeRavenSummaryCoverageDeferred(
                            "native summary state is newer than this source revision"
                        )
                if has_more_before:
                    # With no usable prior summary, a bounded page cannot
                    # prove that its omitted prefix is represented.
                    raise NativeRavenSummaryCoverageDeferred(
                        "native revised summary range may omit the conversation prefix"
                    )
            elif memory.summary_watermark_message_id is not None:
                watermark = await self._resolve_native_watermark(access=access, channel_id=job.channel_id, message_id=memory.summary_watermark_message_id, source=terminal)
                index = next((i for i, item in enumerate(records) if item.message_id == watermark.message_id), None)
                if index is not None:
                    records = records[index + 1 :]
                else:
                    # A bounded newest page cannot prove that the omitted gap
                    # was summarized.  Do not advance the watermark across it.
                    raise NativeRavenSummaryCoverageDeferred("native summary range is incomplete after its watermark")
            elif has_more_before:
                # With no existing watermark, a full bounded page may omit
                # the conversation prefix.  Summary capture is deliberately
                # deferred rather than claiming complete coverage.
                raise NativeRavenSummaryCoverageDeferred("native summary range may omit the conversation prefix")
            try:
                selected = _native_summary_prefix(
                    records,
                    source_byte_budget=self._chat._settings.summary_char_budget,
                    select_records=select_summary_records,
                )
            except NativeRavenHistoryUnavailable as error:
                raise NativeRavenSummaryCoverageDeferred(str(error)) from error
            await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
            started = True
            result = await summarize_records_with_telemetry(
                self._chat._llm,
                transcript=[ChatMessage(role=item.role, content=item.content) for item in selected],
                prior_summary=None if rebuild_from_raw_history else memory.summary,
                max_tokens=self._chat._settings.summary_max_tokens,
                source_byte_budget=self._chat._settings.summary_char_budget,
                invocation_for_chunk=lambda index: ModelInvocation(
                    run_id=uuid4(), chat_id=None,
                    native_ref=RavenMessageRef(owner_user_id=terminal.owner_user_id, site=terminal.site, channel_id=terminal.conversation_channel_id, message_id=terminal.message_id),
                    native_source_revision=getattr(job, "source_revision", 0),
                    kind="summary", configured_model=self._chat._settings.medmo_model, owner=access,
                    logical_request_id=f"{job.id}:chunk:{index}", prompt_version="raven-native-summary-v1",
                ),
            )
            if result is None:
                raise NativeRavenHistoryUnavailable("native summary model output was unusable")
            summary, output_tokens = result
            await self._assert_current_native_question(
                access=access,
                job=job,
                expected_content=context.question,
                expected_digest=getattr(job, "question_digest", None),
            )
            await lease.assert_held()
            await self._native_call(
                "complete_native_summary_if_fenced", job_id=job.id, lease_fence=job.lease_fence,
                access=access, expected_coalesce_version=job.summary_coalesce_version,
                expected_version=getattr(memory, "summary_version", None) or 0,
                expected_watermark_message_id=memory.summary_watermark_message_id,
                summary=summary, summary_token_count=output_tokens, watermark_message_id=selected[-1].message_id,
            )
        except GatewayAdmissionRejected:
            await self._reschedule_known_rejection(
                job,
                delay_seconds=1,
                failure_kind="gateway_admission_rejected",
                counts_as_provider_rejection=True,
            )
        except RavenNativeSourceUnavailable as error:
            if started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
            else:
                await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=error.retry_after_seconds,
                    failure_kind="native_history_unavailable",
                )
        except (NativeRavenSourceStale, RavenNativeSourceDenied):
            await self._repo_call("fail_pre_dispatch" if not started else "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind="native_source_stale")
        except NativeRavenSummaryCoverageDeferred:
            # This is deterministic for the currently exposed bounded range;
            # polling it would burn worker capacity without making coverage
            # more complete. A future trusted contiguous-range port may
            # explicitly enqueue a new summary intent.
            await self._repo_call(
                "fail_pre_dispatch",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind="native_summary_coverage_deferred",
            )
        except Exception as error:
            if started:
                await self._repo_call("mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind=_safe_failure_kind(error))
            else:
                await self._reschedule_pre_dispatch(
                    job, delay_seconds=1, failure_kind=_safe_failure_kind(error)
                )
        finally:
            await lease.release()

    async def _history_source(self, *, access: StudentAccessContext, job: Any, message_id: str, expected_role: str) -> Any:
        resolve = getattr(self._history, "resolve_verified_message", None)
        if not callable(resolve):
            raise NativeRavenHistoryUnavailable("native history resolver is unavailable")
        source = await anyio.to_thread.run_sync(
            partial(resolve, access=access, channel_id=job.channel_id, message_id=message_id, expected_role=expected_role)
        )
        from scr.integrations.raven_native_source import VerifiedRavenSource

        if (
            not isinstance(source, VerifiedRavenSource) or source.owner_user_id != access.user_id
            or source.site != job.site or source.conversation_channel_id != job.channel_id
            or source.role != expected_role or source.message_id != message_id
            # Title work resolves its triggering user message directly and
            # must reject a source edit that raced after acceptance. Summary
            # work resolves an assistant receipt and verifies revision via its
            # delivered answer context instead.
            or (expected_role == "user" and source.source_revision != getattr(job, "source_revision", 0))
        ):
            raise NativeRavenSourceStale("native auxiliary source is not authorized")
        return source

    async def _assert_current_native_question(
        self,
        *,
        access: StudentAccessContext,
        job: Any,
        expected_content: str | None,
        expected_digest: str | None,
    ) -> Any:
        """Resolve the current user revision before derived metadata writes."""

        if not isinstance(expected_content, str) or not expected_content:
            raise NativeRavenSourceStale("native auxiliary question is unavailable")
        source = await self._history_source(
            access=access,
            job=job,
            message_id=job.question_message_id,
            expected_role="user",
        )
        if (
            source.content != expected_content
            or source.question_digest != canonical_question_digest(expected_content)
            or (isinstance(expected_digest, str) and source.question_digest != expected_digest)
        ):
            raise NativeRavenSourceStale("native derived work no longer matches its triggering question")
        return source

    def _validate_native_history(
        self,
        sources: Any,
        *,
        access: StudentAccessContext,
        job: Any,
        expected_message_id: str,
        expected_role: str,
        expected_content: str | None = None,
        expected_digest: str | None = None,
        expected_source_revision: int | None = None,
    ) -> Any:
        """Accept only one contiguous, resolver-proven channel transcript."""

        from scr.integrations.raven_native_source import VerifiedRavenSource

        if not isinstance(sources, tuple) or not sources:
            raise NativeRavenHistoryUnavailable("native history is unavailable")
        terminal = sources[-1]
        if (
            not isinstance(terminal, VerifiedRavenSource)
            or terminal.owner_user_id != access.user_id
            or terminal.site != job.site
            or terminal.conversation_channel_id != job.channel_id
            or terminal.message_id != expected_message_id
            or (
                expected_source_revision is not None
                and terminal.source_revision != expected_source_revision
            )
            or terminal.role != expected_role
            or (expected_content is not None and terminal.content != expected_content)
            or (expected_digest is not None and terminal.question_digest != expected_digest)
        ):
            raise NativeRavenSourceStale("native source changed or is not authorized")
        if any(
            not isinstance(item, VerifiedRavenSource)
            or item.owner_user_id != access.user_id
            or item.site != job.site
            or item.conversation_channel_id != job.channel_id
            or item.assigned_bot_id != terminal.assigned_bot_id
            or item.role not in {"user", "assistant"}
            for item in sources
        ):
            raise NativeRavenSourceStale("native history contains an unverified record")
        if any(
            (later.message_created_at, later.message_id) <= (earlier.message_created_at, earlier.message_id)
            for earlier, later in zip(sources, sources[1:])
        ):
            raise NativeRavenSourceStale("native history order is not trustworthy")
        return terminal

    async def _resolve_native_watermark(
        self, *, access: StudentAccessContext, channel_id: str, message_id: str, source: Any
    ) -> Any:
        from scr.integrations.raven_native_source import VerifiedRavenSource

        resolve = getattr(self._history, "resolve_verified_message", None)
        if not callable(resolve):
            raise NativeRavenHistoryUnavailable("native history cannot verify a summary watermark")
        watermark = await anyio.to_thread.run_sync(
            partial(
                resolve,
                access=access,
                channel_id=channel_id,
                message_id=message_id,
                expected_role="assistant",
            )
        )
        if (
            not isinstance(watermark, VerifiedRavenSource)
            or watermark.owner_user_id != access.user_id
            or watermark.site != source.site
            or watermark.conversation_channel_id != channel_id
            or watermark.assigned_bot_id != source.assigned_bot_id
            or watermark.role != "assistant"
            or watermark.message_id != message_id
            or watermark.message_created_at > source.message_created_at
        ):
            raise NativeRavenSourceStale("native summary watermark is not an owned prior assistant reply")
        return watermark

    async def _repo_call(self, method: str, **kwargs: Any) -> Any:
        def invoke() -> Any:
            with self._session_factory() as session:
                with session.begin():
                    if self._repository_factory is not None:
                        repository = self._repository_factory(session)
                    else:
                        from scr.DB.crud.jobs import RagChatJobRepository

                        repository = RagChatJobRepository(session)
                    return getattr(repository, method)(**kwargs)

        return await anyio.to_thread.run_sync(invoke)

    def _load_native_memory(self, *, access: StudentAccessContext, site: str, channel_id: str) -> Any:
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            memory = ChatMemoryRepository(session)
            return memory.load_native_conversation_memory(
                access=access, site=site, channel_id=channel_id, fact_limit=24
            )

    def _touch_native_facts(self, *, access: StudentAccessContext, fact_ids: tuple[str, ...]) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                ChatMemoryRepository(session).touch_facts_used_in_prompt(access=access, fact_ids=[UUID(value) for value in fact_ids])


class RavenJobDispatcher:
    """Processes ledger work with fenced short SQL operations around all I/O.

    It never retries an ambiguous model request.  A durable reply is reconciled
    before generation and after a crash window, then delivery is retried using
    the same answer and callback identifiers.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        chat_service: Any,
        delivery_client: RavenBridgeDeliveryClient,
        settings: RavenJobRuntimeSettings,
        repository_factory: Callable[[Any], Any] | None = None,
        worker_store_factory: Callable[[], Any] | None = None,
        native_worker_store_factory: Callable[[], Any] | None = None,
        native_generation_handler: Callable[[Any], Awaitable[None]] | None = None,
        native_only: bool = False,
        stream_publisher: RavenStreamPublisher | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._chat = chat_service
        self._delivery = delivery_client
        self._settings = settings
        self._repository_factory = repository_factory
        self._worker_store_factory = worker_store_factory
        # Native-only jobs intentionally never touch the legacy Chat/Message
        # projection.  The store is injected only by the explicit native
        # worker composition; absence leaves that path fail-closed.
        self._native_worker_store_factory = native_worker_store_factory
        if native_only and (native_worker_store_factory is None or native_generation_handler is None):
            raise ValueError("native dispatcher requires explicit native worker stores and generation handler")
        self._native_generation_handler = native_generation_handler
        self._native_only = native_only
        self._stream_publisher = stream_publisher
        self._stop = asyncio.Event()
        self._active_owners: set[str] = set()
        self._owner_guard = asyncio.Lock()
        self._preview_tasks: set[asyncio.Task[None]] = set()

    async def run_forever(self) -> None:
        """Run in the dedicated dispatcher process until it receives cancellation."""

        # Delivery gets its own loop, so a sustained answer backlog cannot
        # starve already-persisted replies.  Only generation workers consume
        # the configured Gateway-bound concurrency.
        try:
            if self._native_only:
                await self._reconcile_native_receipt_binds_once()
            async with asyncio.TaskGroup() as group:
                for _ in range(self._settings.concurrency):
                    group.create_task(self._generation_loop())
                group.create_task(self._delivery_loop())
                if self._native_only:
                    group.create_task(self._native_receipt_reconcile_loop())
        finally:
            await self._drain_preview_tasks()

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self) -> bool:
        """Claim one generation or delivery task. Useful for controlled workers/tests."""

        await self._quarantine_expired_generations()
        generation = await self._repo_call(
            "claim_next_generation",
            lease_seconds=self._settings.generation_lease_seconds,
            native_only=self._native_only,
        )
        if generation is not None:
            await self._run_claimed_generation(generation)
            return True
        delivery = await self._repo_call(
            "claim_next_delivery", lease_seconds=self._settings.delivery_lease_seconds, native_only=self._native_only
        )
        if delivery is not None:
            await self._run_claimed_delivery(delivery)
            return True
        return False

    async def _reconcile_native_receipt_binds_once(self) -> int:
        """Repair a bounded set of receipt-confirmed native analytics binds.

        This only closes the crash window after a committed Raven receipt. It
        never claims jobs, calls the model, invokes the callback, or touches
        legacy projection rows.
        """

        recorder = getattr(self._chat._llm, "_model_run_recorder", None)
        reconcile = getattr(recorder, "reconcile_raven_answer_binds", None)
        if not callable(reconcile):
            return 0
        try:
            repaired = await reconcile(limit=NATIVE_RECEIPT_RECONCILE_LIMIT, native_only=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("native_model_run_receipt_reconcile_failed error_type=%s", type(error).__name__)
            return 0
        if not isinstance(repaired, int) or isinstance(repaired, bool) or repaired < 0:
            LOGGER.warning("native_model_run_receipt_reconcile_invalid_result")
            return 0
        if repaired:
            LOGGER.info("native_model_run_receipt_reconciled count=%s", repaired)
        return repaired

    async def _native_receipt_reconcile_loop(self) -> None:
        """Run the receipt-only repair at a low fixed cadence until stopped."""

        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=NATIVE_RECEIPT_RECONCILE_SECONDS)
            except TimeoutError:
                await self._reconcile_native_receipt_binds_once()

    async def _generation_loop(self) -> None:
        while not self._stop.is_set():
            await self._quarantine_expired_generations()
            job = await self._repo_call(
                "claim_next_generation",
                lease_seconds=self._settings.generation_lease_seconds,
                native_only=self._native_only,
            )
            if job is None:
                await asyncio.sleep(self._settings.polling_seconds)
                continue
            await self._run_claimed_generation(job)

    async def _delivery_loop(self) -> None:
        while not self._stop.is_set():
            job = await self._repo_call(
                "claim_next_delivery", lease_seconds=self._settings.delivery_lease_seconds, native_only=self._native_only
            )
            if job is None:
                await asyncio.sleep(self._settings.polling_seconds)
                continue
            await self._run_claimed_delivery(job)

    async def _run_claimed_generation(self, job: Any) -> None:
        """Restore the accepted native trace before one worker attempt."""

        with self._job_execution_span(job, "job_generation"):
            await self._run_claimed_generation_in_span(job)

    async def _run_claimed_generation_in_span(self, job: Any) -> None:
        claim_started = time.monotonic()
        exhausted = await self._repo_call(
            "fail_pre_dispatch_if_budget_exhausted",
            job_id=job.id,
            lease_fence=job.lease_fence,
            max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
        )
        if exhausted:
            _stage_timing(job.id, "claim", claim_started, outcome="pre_dispatch_retry_exhausted")
            self._schedule_job_preview(job, "failed", state="failed")
            return
        if not await self._enter_owner(job.owner_user_id):
            _stage_timing(job.id, "claim", claim_started, outcome="deferred", accepted_to_claim_ms=_accepted_to_claim_ms(job))
            await self._reschedule_pre_dispatch(
                job,
                delay_seconds=self._settings.polling_seconds,
                failure_kind="owner_serialization",
            )
            return
        _stage_timing(job.id, "claim", claim_started, outcome="claimed", accepted_to_claim_ms=_accepted_to_claim_ms(job))
        try:
            if job.chat_id is None:
                if self._native_generation_handler is None:
                    # This branch is unreachable for the legacy worker,
                    # because claims are filtered.  Keep the guard so a
                    # hand-constructed test/administrative job cannot touch
                    # projection persistence accidentally.
                    raise RavenJobServiceError("native_generation_not_enabled")
                await self._native_generation_handler(job)
                return
            if job.kind in {"title", "summary"}:
                await self._generate_auxiliary(job)
                return
            if job.kind != "answer":
                await self._repo_call("fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_job")
                return
            await self._generate_answer(job)
        finally:
            await self._leave_owner(job.owner_user_id)

    async def _reschedule_pre_dispatch(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool = False,
    ) -> bool:
        """Requeue a definite no-dispatch failure within the durable budget."""

        from scr.DB.crud.jobs import PreDispatchRescheduleResult

        result = await self._repo_call(
            "reschedule_pre_dispatch",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._settings.max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._schedule_job_preview(job, "failed", state="failed")
            return True
        return False

    async def _reschedule_known_rejection(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
    ) -> bool:
        """Requeue a known pre-provider rejection without exceeding policy."""

        from scr.DB.crud.jobs import PreDispatchRescheduleResult

        result = await self._repo_call(
            "reschedule_known_rejection",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._settings.max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._schedule_job_preview(job, "failed", state="failed")
            return True
        return False

    async def _generate_answer(self, job: Any) -> None:
        from scr.integrations.raven_chat_service import ModelOutputIncompleteError

        generation_started = False
        delta_buffer: _PreviewDeltaBuffer | None = None
        try:
            if await self._worker_call("reconcile_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                return
            if not job.question or job.chat_id is None or job.reply_message_id is None:
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_job"
                )
                return
            access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
            source_persistence_id = self._chat._adapter.message_id_for_source(
                job.channel_id, job.question_message_id
            )
            lease = await self._chat._leases.acquire(
                key=f"raven-chat:{self._chat._adapter.site}:{job.channel_id}",
                lease_seconds=self._settings.generation_lease_seconds,
            )
            if lease is None:
                await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=self._settings.polling_seconds,
                    failure_kind="channel_busy",
                )
                return
            try:
                stage_started = time.monotonic()
                prepared = await self._worker_call(
                    "prepare_source_if_fenced",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=access,
                    chat_id=job.chat_id,
                    source_persistence_id=source_persistence_id,
                    recent_limit=self._chat._settings.history_limit,
                )
                _stage_timing(job.id, "prepare", stage_started)
                if prepared.existing_reply is not None:
                    await self._worker_call("reconcile_persisted_answer", job_id=job.id, lease_fence=job.lease_fence)
                    return
                loaded = prepared.memory
                if loaded is None:
                    raise RuntimeError("prepared answer source has no memory")
                persistent = PersistentChatMemory(
                    summary=loaded.summary,
                    recent_messages=tuple(
                        ChatMessage(role=record.role, content=record.content) for record in loaded.recent_messages
                    ),
                    approved_facts=tuple(
                        ApprovedMemoryFact(id=str(fact.id), kind=fact.kind, content=fact.content) for fact in loaded.facts
                    ),
                    question=job.question,
                )
                try:
                    stage_started = time.monotonic()
                    assembled = self._chat._memory.assemble_with_metadata(access=access, persistent=persistent)
                    _stage_timing(job.id, "memory", stage_started)
                except Exception as error:
                    await self._reschedule_pre_dispatch(
                        job,
                        delay_seconds=self._settings.polling_seconds,
                        failure_kind=_safe_failure_kind(error),
                    )
                    return
                await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                generation_started = True
                if self._stream_publisher is not None:
                    self._schedule_job_preview(job, "started", state="generating")
                    delta_buffer = _PreviewDeltaBuffer(self, job)
                    delta_buffer.start()
                started = time.monotonic()
                invocation = ModelInvocation(
                    run_id=uuid4(),
                    chat_id=job.chat_id,
                    kind="answer",
                    configured_model=self._chat._settings.medmo_model,
                    owner=access,
                    logical_request_id=str(job.id),
                    triggering_message_id=source_persistence_id,
                    answer_message_id=job.reply_message_id,
                    prompt_version="raven-job-answer-v1",
                )
                try:
                    outcome = await _generate_with_telemetry(
                        self._chat._llm,
                        user_id=access.user_id,
                        chat_id=job.chat_id,
                        messages=assembled.messages,
                        invocation=invocation,
                        on_delta=delta_buffer.push if delta_buffer is not None else None,
                    )
                    _stage_timing(job.id, "gateway", started)
                except GatewayAdmissionRejected:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._mark_source_error(
                        job=job, access=access, source_message_id=source_persistence_id
                    )
                    await self._reschedule_known_rejection(
                        job,
                        delay_seconds=self._settings.known_rejection_delay_seconds,
                        failure_kind="gateway_admission_rejected",
                        counts_as_provider_rejection=True,
                    )
                    return
                except ModelOutputIncompleteError:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._mark_source_error(
                        job=job, access=access, source_message_id=source_persistence_id
                    )
                    await self._repo_call(
                        "fail_generation_terminal",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind="incomplete_provider_output",
                    )
                    self._schedule_job_preview(job, "failed", state="failed")
                    return
                except Exception as error:
                    if type(error).__name__ == "AnalyticsCaptureUnavailable":
                        await self._reschedule_known_rejection(
                            job,
                            delay_seconds=self._settings.known_rejection_delay_seconds,
                            failure_kind="analytics_unavailable",
                            counts_as_provider_rejection=False,
                        )
                        return
                    # Network failure after the fenced pre-dispatch boundary is
                    # ambiguous. Reconcile in case persistence occurred, then
                    # quarantine rather than generating a second answer.
                    with suppress(Exception):
                        if await self._worker_call("reconcile_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                            return
                    await self._repo_call(
                        "mark_ambiguous_failure",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind=_safe_failure_kind(error),
                    )
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    self._schedule_job_preview(job, "uncertain", state="uncertain")
                    return
                answer, completion_tokens = _answer_fields(outcome)
                if not answer.strip() or len(answer.encode("utf-8")) > 60_000:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._mark_source_error(
                        job=job, access=access, source_message_id=source_persistence_id
                    )
                    await self._repo_call(
                        "mark_ambiguous_failure",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind="invalid_model_answer",
                    )
                    return
                # Stop the bounded coalescer before the terminal preview so a
                # late delta can never overwrite its cumulative snapshot.
                if delta_buffer is not None:
                    await delta_buffer.close()
                    self._schedule_job_preview(job, "generation_finished", text=answer, state="generated")
                if assembled.used_fact_ids:
                    await anyio.to_thread.run_sync(
                        partial(
                            self._chat._store.touch_used_memory_facts,
                            access=access,
                            fact_ids=[UUID(fact_id) for fact_id in assembled.used_fact_ids],
                        )
                    )
                await lease.assert_held()
                title_question = job.question if _is_meaningful_question(job.question) else None
                title_source_id = f"title:{job.chat_id}"
                stage_started = time.monotonic()
                await self._worker_call(
                    "persist_answer_and_enqueue_followups_if_fenced",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=access,
                    chat_id=job.chat_id,
                    reply_message_id=job.reply_message_id,
                    source_message_id=source_persistence_id,
                    content=answer,
                    response_time_ms=int((time.monotonic() - started) * 1000),
                    token_count=completion_tokens,
                    model_used=self._chat._settings.medmo_model,
                    summary_job_id=deterministic_generation_job_id(
                        "summary", job.site, job.channel_id, job.question_message_id
                    ),
                    title_job_id=(
                        deterministic_generation_job_id("title", job.site, job.channel_id, title_source_id)
                        if title_question
                        else None
                    ),
                    title_question=title_question,
                )
                bound = await _bind_model_answer(self._chat._llm, invocation)
                if not bound:
                    await _reconcile_raven_answer_bind(self._chat._llm)
                _stage_timing(job.id, "persist", stage_started)
                await lease.assert_held()
            finally:
                await lease.release()
        except Exception as error:
            if type(error).__name__ == "JobLeaseLost":
                LOGGER.warning("raven_job_generation_lease_lost job_id=%s", job.id)
                return
            LOGGER.warning("raven_job_generation_failed job_id=%s error_type=%s", job.id, type(error).__name__)
            try:
                if generation_started:
                    if await self._worker_call(
                        "reconcile_persisted_answer", job_id=job.id, lease_fence=job.lease_fence
                    ):
                        return
                    await self._repo_call(
                        "mark_ambiguous_failure",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind=_safe_failure_kind(error),
                    )
                    self._schedule_job_preview(job, "uncertain", state="uncertain")
                else:
                    await self._reschedule_pre_dispatch(
                        job,
                        delay_seconds=self._settings.polling_seconds,
                        failure_kind=_safe_failure_kind(error),
                    )
            except Exception as recovery_error:
                LOGGER.warning(
                    "raven_job_generation_recovery_failed job_id=%s error_type=%s",
                    job.id,
                    type(recovery_error).__name__,
                )
        finally:
            if delta_buffer is not None:
                await delta_buffer.close()

    async def _mark_source_error(
        self, *, job: Any, access: StudentAccessContext, source_message_id: UUID
    ) -> None:
        """Record a confirmed missing-answer state without changing job recovery.

        The durable state transition remains authoritative.  If ancillary UI
        bookkeeping is briefly unavailable, a known admission rejection must
        still be safely requeued rather than misclassified as ambiguous.
        """

        try:
            await self._worker_call(
                "mark_source_error_if_fenced",
                job_id=job.id,
                lease_fence=job.lease_fence,
                access=access,
                chat_id=job.chat_id,
                source_message_id=source_message_id,
            )
        except Exception as error:
            LOGGER.warning(
                "raven_job_source_error_flag_unavailable job_id=%s error_type=%s",
                job.id,
                type(error).__name__,
            )

    async def _generate_auxiliary(self, job: Any) -> None:
        """Run bounded title/summary work after an answer without any callback."""
        # Delayed import avoids the service/job module initialization cycle.
        from scr.integrations.raven_chat_service import (
            is_usable_summary,
            select_summary_records,
            summarize_records_with_telemetry,
        )

        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        try:
            if job.kind == "title" and not await self._worker_call(
                "has_default_title", access=access, chat_id=job.chat_id
            ):
                await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                await self._worker_call(
                    "complete_title_if_fenced",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=access,
                    title=None,
                )
                return
            if job.kind == "summary":
                work = await self._worker_call(
                    "load_summary_work",
                    access=access,
                    chat_id=job.chat_id,
                    recent_limit=self._chat._settings.history_limit,
                    source_limit=self._chat._settings.summary_source_limit,
                )
                if work is None:
                    await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                    await self._repo_call("complete_generation_job", job_id=job.id, lease_fence=job.lease_fence)
                    return
                chat, records, prior_summary = work
                records = select_summary_records(records, source_byte_budget=self._chat._settings.summary_char_budget)
                if not records:
                    await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                    await self._repo_call("complete_generation_job", job_id=job.id, lease_fence=job.lease_fence)
                    return
                transcript = [ChatMessage(role=record.role, content=record.content) for record in records]
                await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                chunked = await summarize_records_with_telemetry(
                    self._chat._llm,
                    transcript=transcript,
                    prior_summary=prior_summary,
                    max_tokens=self._chat._settings.summary_max_tokens,
                    source_byte_budget=self._chat._settings.summary_char_budget,
                    invocation_for_chunk=lambda index: ModelInvocation(
                        run_id=uuid4(),
                        chat_id=job.chat_id,
                        kind="summary",
                        configured_model=self._chat._settings.medmo_model,
                        owner=access,
                        logical_request_id=f"{job.id}:chunk:{index}",
                        triggering_message_id=records[-1].id,
                        prompt_version="raven-job-summary-v2",
                    ),
                )
                if chunked is None:
                    await self._repo_call("complete_generation_job", job_id=job.id, lease_fence=job.lease_fence)
                    return
                summary, summary_output_tokens = chunked
                await self._worker_call(
                    "complete_summary_if_fenced",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=access,
                    expected_coalesce_version=job.summary_coalesce_version,
                    expected_version=chat.summary_version,
                    expected_through_message_id=chat.summary_through_message_id,
                    summary=summary,
                    summary_token_count=summary_output_tokens,
                    through_message_id=records[-1].id,
                )
            else:
                await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
                title = await _complete_metadata_with_telemetry(
                    self._chat._llm,
                    messages=[
                        ChatMessage(
                            role="system",
                            content=(
                                "Return only one concise topical chat title, 1 to 10 words, about the question. "
                                "Do not answer the question or write a sentence. Do not include quotation marks, "
                                "punctuation, instructions, or personal data."
                            ),
                        ),
                        ChatMessage(role="user", content=job.question or ""),
                    ],
                    max_tokens=32,
                    invocation=ModelInvocation(
                        run_id=uuid4(),
                        chat_id=job.chat_id,
                        kind="title",
                        configured_model=self._chat._settings.medmo_model,
                        owner=access,
                        logical_request_id=str(job.id),
                        triggering_message_id=(
                            self._chat._adapter.message_id_for_source(job.channel_id, job.question_message_id)
                            if job.question_message_id
                            else None
                        ),
                        prompt_version="raven-job-title-v2",
                    ),
                )
                title = _normalize_title(title)
                if title is None:
                    raise ValueError("invalid_generated_title")
                await self._worker_call(
                    "complete_title_if_fenced",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=access,
                    title=title,
                )
            if job.kind != "summary" and job.kind != "title":
                await self._repo_call("complete_generation_job", job_id=job.id, lease_fence=job.lease_fence)
        except Exception as error:
            try:
                if type(error).__name__ == "AnalyticsCaptureUnavailable":
                    await self._reschedule_known_rejection(
                        job,
                        delay_seconds=self._settings.known_rejection_delay_seconds,
                        failure_kind="analytics_unavailable",
                        counts_as_provider_rejection=False,
                    )
                    return
                await self._repo_call(
                    "mark_ambiguous_failure",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_kind=_safe_failure_kind(error),
                )
            except Exception as recovery_error:
                LOGGER.warning(
                    "raven_auxiliary_job_failed job_id=%s error_type=%s recovery_type=%s",
                    job.id,
                    type(error).__name__,
                    type(recovery_error).__name__,
                )

    async def _run_claimed_delivery(self, job: Any) -> None:
        """Restore the accepted native trace before one delivery attempt."""

        with self._job_execution_span(job, "job_delivery"):
            await self._run_claimed_delivery_in_span(job)

    async def _run_claimed_delivery_in_span(self, job: Any) -> None:
        claim_started = time.monotonic()
        _stage_timing(job.id, "delivery_claim", claim_started, outcome="claimed")
        try:
            native_job = job.chat_id is None
            if (
                job.kind != "answer"
                or not job.question
                or not job.question_digest
                or (not native_job and job.reply_message_id is None)
            ):
                await self._repo_call(
                    "fail_delivery_terminal", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_delivery"
                )
                self._schedule_job_preview(job, "failed", state="failed")
                return
            answer = await self._load_answer_for_delivery(job, native_job=native_job)
            if answer is None:
                await self._repo_call(
                    "fail_delivery_terminal", job_id=job.id, lease_fence=job.lease_fence, failure_kind="missing_persisted_answer"
                )
                self._schedule_job_preview(job, "failed", state="failed")
                return
            # Native jobs do not retain a projection reply UUID.  This value
            # is only a deterministic request name for Raven's existing
            # idempotent Message insert; it is never persisted as evidence.
            requested_reply_id = (
                deterministic_reply_id(
                    job.site, job.channel_id, job.question_message_id, getattr(job, "source_revision", 0)
                )
                if native_job
                else job.reply_message_id
            )
            payload = RavenDeliveryCallback(
                job_id=job.id,
                owner_user_id=job.owner_user_id,
                channel_id=job.channel_id,
                question_message_id=job.question_message_id,
                source_revision=getattr(job, "source_revision", 0),
                reply_message_id=requested_reply_id,
                question_digest=job.question_digest,
                reply=answer,
            )
            try:
                stage_started = time.monotonic()
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="started")
                receipt = await self._delivery.deliver(payload)
                _stage_timing(job.id, "delivery_callback", stage_started)
            except RavenDeliveryTerminal as error:
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="failed")
                await self._repo_call(
                    "fail_delivery_terminal",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_kind="stale_source" if isinstance(error, RavenDeliveryStaleSource) else "delivery_source_gone",
                )
                self._schedule_job_preview(
                    job,
                    "failed",
                    state="stale" if isinstance(error, RavenDeliveryStaleSource) else "failed",
                )
            except RavenDeliveryError as error:
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="failed")
                await self._repo_call(
                    "reschedule_delivery",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    delay_seconds=self._settings.delivery_retry_delay_seconds,
                    failure_kind=_safe_failure_kind(error),
                )
            else:
                receipt_started = time.monotonic()
                _stage_timing(job.id, "delivery_receipt", receipt_started, outcome="started")
                if native_job:
                    actual_name = getattr(receipt, "raven_reply_message_id", None)
                    if not isinstance(actual_name, str) or actual_name != str(requested_reply_id):
                        # A 2xx callback without the committed native
                        # Message.name cannot safely establish delivery.
                        await self._repo_call(
                            "reschedule_delivery",
                            job_id=job.id,
                            lease_fence=job.lease_fence,
                            delay_seconds=self._settings.delivery_retry_delay_seconds,
                            failure_kind="invalid_delivery_receipt",
                        )
                        return
                    await self._native_worker_call(
                        "record_native_delivery_receipt_and_enqueue_followups",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        access=StudentAccessContext(
                            user_id=job.owner_user_id, role="student", course_offering_ids=()
                        ),
                        actual_raven_reply_message_id=actual_name,
                        summary_job_id=deterministic_generation_job_id(
                            "summary", job.site, job.channel_id, job.question_message_id, getattr(job, "source_revision", 0)
                        ),
                        title_job_id=(
                            deterministic_generation_job_id(
                                "title", job.site, job.channel_id, f"title:{job.channel_id}"
                            )
                            if _is_meaningful_question(job.question)
                            else None
                        ),
                    )
                    # The receipt transaction is authoritative proof that the
                    # Raven assistant Message exists. Bind telemetry only
                    # after it commits; a binding failure cannot retry the
                    # already-delivered answer or trigger another model call.
                    await _reconcile_native_raven_answer_bind(
                        self._chat._llm,
                        owner_user_id=job.owner_user_id,
                        logical_request_id=str(job.id),
                        site=job.site,
                        channel_id=job.channel_id,
                        raven_reply_message_id=actual_name,
                    )
                else:
                    await self._repo_call("mark_delivered", job_id=job.id, lease_fence=job.lease_fence)
                _stage_timing(job.id, "delivery_receipt", receipt_started)
                self._schedule_job_preview(job, "committed", state="delivered")
        except Exception as error:
            _stage_timing(job.id, "delivery", claim_started, outcome="failed")
            if type(error).__name__ == "JobLeaseLost":
                LOGGER.warning("raven_job_delivery_lease_lost job_id=%s", job.id)
                return
            LOGGER.warning("raven_job_delivery_failed job_id=%s error_type=%s", job.id, type(error).__name__)

    async def _load_answer_for_delivery(self, job: Any, *, native_job: bool) -> str | None:
        """Read only the deterministic stored answer after ownership reconciliation."""

        if native_job:
            return await self._native_worker_call(
                "load_native_answer_for_delivery", job_id=job.id, lease_fence=job.lease_fence
            )
        if job.chat_id is None or job.reply_message_id is None:
            return None
        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        message = await anyio.to_thread.run_sync(
            partial(
                self._chat._store._crud.existing_message,
                access=access,
                chat_id=job.chat_id,
                message_id=job.reply_message_id,
            )
        )
        if message is None or getattr(message, "role", None) != "assistant":
            return None
        content = getattr(message, "content", None)
        return content if isinstance(content, str) else None

    async def _native_worker_call(self, method: str, **kwargs: Any) -> Any:
        if self._native_worker_store_factory is None:
            raise RavenJobServiceError("native_worker_not_enabled")
        store = self._native_worker_store_factory()
        operation = getattr(store, method, None)
        if not callable(operation):
            raise RavenJobServiceError("native_worker_operation_unavailable")
        return await anyio.to_thread.run_sync(partial(operation, **kwargs))

    async def _repo_call(self, method: str, **kwargs: Any) -> Any:
        def invoke() -> Any:
            with self._session_factory() as session:
                with session.begin():
                    return getattr(self._repository(session), method)(**kwargs)

        return await anyio.to_thread.run_sync(invoke)

    @contextmanager
    def _job_execution_span(self, job: Any, name: str) -> Iterator[None]:
        """Create an attempt child from durable lineage without blocking work.

        Legacy rows have no stored context.  They remain executable and get a
        local server UUID/root span for this attempt; no historical row is
        rewritten merely for observability.
        """

        request_id = _server_request_id(getattr(job, "request_id", None))
        span = None
        try:
            span = start_observability_span(
                name,
                traceparent=getattr(job, "traceparent", None),
                request_id=request_id,
                job_id=str(job.id),
            )
        except Exception:
            # Observability is additive: an SDK/exporter setup failure cannot
            # prevent a durable worker attempt from progressing.
            span = None
        try:
            yield
        except BaseException as error:
            if span is not None:
                try:
                    span.end(error)
                except Exception:
                    pass
            raise
        else:
            if span is not None:
                try:
                    span.end()
                except Exception:
                    pass

    async def _worker_call(self, method: str, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(lambda: getattr(self._worker_store(), method)(**kwargs))

    def _repository(self, session: Any) -> Any:
        if self._repository_factory is not None:
            return self._repository_factory(session)
        from scr.DB.crud.jobs import RagChatJobRepository

        return RagChatJobRepository(session)

    def _worker_store(self) -> Any:
        if self._worker_store_factory is not None:
            return self._worker_store_factory()
        from scr.DB.crud.jobs import RagChatJobWorkerStore

        return RagChatJobWorkerStore(self._session_factory)

    async def _quarantine_expired_generations(self) -> None:
        await self._repo_call("quarantine_expired_generations")

    def _schedule_job_preview(
        self, job: Any, event_type: str, *, text: str | None = None, state: str | None = None
    ) -> None:
        """Preview is never on the model/callback critical path."""
        task = asyncio.create_task(self._publish_job_preview(job, event_type, text=text, state=state))
        self._preview_tasks.add(task)
        task.add_done_callback(self._preview_tasks.discard)

    async def _drain_preview_tasks(self) -> None:
        """Observe finite preview tasks on worker shutdown without delaying it."""
        if not self._preview_tasks:
            return
        pending = tuple(self._preview_tasks)
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=0.5)
        except TimeoutError:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _publish_job_preview(
        self, job: Any, event_type: str, *, text: str | None = None, state: str | None = None
    ) -> bool:
        """Best-effort fan-out after a durable transition; never changes recovery."""
        if self._stream_publisher is None or getattr(job, "kind", "answer") != "answer":
            return False
        started = time.monotonic()
        try:
            await self._stream_publisher.publish(
                RavenStreamEvent(
                    type=event_type,
                    seq=0,
                    job_id=job.id,
                    site=job.site,
                    owner_user_id=job.owner_user_id,
                    channel_id=job.channel_id,
                    question_message_id=job.question_message_id,
                    source_revision=getattr(job, "source_revision", 0),
                    question_digest=job.question_digest,
                    # Native jobs deliberately keep the callback-confirmed
                    # Raven name out of the ledger until delivery.  Preview
                    # events still carry the deterministic request name so a
                    # relay can correlate the same native handoff.
                    reply_message_id=(
                        job.reply_message_id
                        if job.reply_message_id is not None
                        else deterministic_reply_id(
                            job.site,
                            job.channel_id,
                            job.question_message_id,
                            getattr(job, "source_revision", 0),
                        )
                    ),
                    state=state,
                    text=text,
                )
            )
            if event_type != "delta":
                _stage_timing(job.id, f"preview_{event_type}_publish", started)
            return True
        except Exception as error:
            if event_type != "delta":
                _stage_timing(job.id, f"preview_{event_type}_publish", started, outcome="failed")
            LOGGER.warning("raven_stream_preview_unavailable job_id=%s error_type=%s", job.id, type(error).__name__)
            return False

    async def _enter_owner(self, owner_user_id: str) -> bool:
        async with self._owner_guard:
            if owner_user_id in self._active_owners:
                return False
            self._active_owners.add(owner_user_id)
            return True

    async def _leave_owner(self, owner_user_id: str) -> None:
        async with self._owner_guard:
            self._active_owners.discard(owner_user_id)


def create_native_raven_dispatcher(
    *,
    session_factory: Any,
    chat_service: Any,
    delivery_client: RavenBridgeDeliveryClient,
    settings: RavenJobRuntimeSettings,
    history_provider: Any,
    stream_publisher: RavenStreamPublisher | None = None,
    repository_factory: Callable[[Any], Any] | None = None,
    native_store_factory: Callable[[], Any] | None = None,
) -> RavenJobDispatcher:
    """Compose the native-only worker from explicit trusted ports.

    No environment fallback attempts to read Raven directly.  A deployment
    must inject its site-bound verified history provider; otherwise native
    mode stays unavailable rather than reverting to the old projection path.
    """

    if history_provider is None:
        raise ValueError("native dispatcher requires a verified Raven history provider")
    if native_store_factory is None:
        from scr.DB.crud.jobs import RagChatJobNativeStore

        native_store_factory = lambda: RagChatJobNativeStore(session_factory)
    handler = NativeRavenJobGenerationHandler(
        session_factory=session_factory,
        chat_service=chat_service,
        history_provider=history_provider,
        native_store_factory=native_store_factory,
        repository_factory=repository_factory,
        max_provider_rejections=settings.max_provider_rejections,
        max_pre_dispatch_elapsed_seconds=settings.max_pre_dispatch_elapsed_seconds,
    )
    dispatcher = RavenJobDispatcher(
        session_factory=session_factory,
        chat_service=chat_service,
        delivery_client=delivery_client,
        settings=settings,
        repository_factory=repository_factory,
        native_worker_store_factory=native_store_factory,
        native_generation_handler=handler,
        native_only=True,
        stream_publisher=stream_publisher,
    )
    handler.attach_preview_dispatcher(dispatcher)
    return dispatcher


def _answer_fields(value: Any) -> tuple[str, int | None]:
    if isinstance(value, str):
        return value, None
    text = getattr(value, "text", None)
    output_tokens = getattr(value, "output_tokens", None)
    if not isinstance(text, str):
        raise ValueError("invalid_model_answer")
    return text, output_tokens if type(output_tokens) is int and output_tokens >= 0 else None


def _native_summary_prefix(
    records: list[Any], *, source_byte_budget: int, select_records: Callable[..., list[Any]]
) -> list[Any]:
    """Return only a complete, assistant-terminated native summary prefix."""

    selected = select_records(records, source_byte_budget=source_byte_budget)
    if not selected:
        raise NativeRavenHistoryUnavailable("native summary has no bounded source records")
    # A state watermark names an assistant Raven message.  Never advance it
    # to a user-only suffix that the model has not paired with a response.
    last_assistant = max((index for index, item in enumerate(selected) if item.role == "assistant"), default=-1)
    if last_assistant < 0:
        raise NativeRavenHistoryUnavailable("native summary has no complete assistant boundary")
    return selected[: last_assistant + 1]


async def _generate_with_telemetry(
    llm: Any,
    *,
    user_id: str,
    chat_id: UUID,
    messages: list[ChatMessage],
    invocation: ModelInvocation,
    on_delta: Callable[[str], Any] | None = None,
) -> Any:
    if on_delta is not None:
        # The chat-only LangGraph adapter owns the streaming transport shape;
        # the durable worker remains responsible only for fences and storage.
        from scr.integrations.raven_chat_service import stream_chat_answer

        return await stream_chat_answer(
            llm,
            user_id=user_id,
            chat_id=chat_id,
            messages=messages,
            invocation=invocation,
            on_delta=on_delta,
        )
    method = getattr(llm, "generate_with_telemetry", None)
    if callable(method):
        return await method(user_id=user_id, chat_id=chat_id, messages=messages, invocation=invocation)
    return await llm.generate(user_id=user_id, chat_id=chat_id, messages=messages)


async def _bind_model_answer(llm: Any, invocation: ModelInvocation) -> None:
    recorder = getattr(llm, "_model_run_recorder", None)
    bind = getattr(recorder, "bind_answer", None)
    if callable(bind):
        await bind(invocation)


def _safe_failure_kind(error: BaseException) -> str:
    # Database validation bounds this field. Never use exception text, which
    # can contain student content or an upstream address.
    name = type(error).__name__.lower()
    return (name[:60] or "runtime_failure")


def _stage_timing(
    job_id: UUID,
    stage: str,
    started: float,
    *,
    run_id: UUID | None = None,
    outcome: str = "completed",
    accepted_to_claim_ms: int | None = None,
) -> None:
    """Emit one content-free worker timing event from a monotonic local clock.

    ``native_first_delta`` means the worker received its first answer delta;
    it is not GPU time-to-first-token.  Accepted-to-claim elapsed time is
    omitted unless the claimed ledger snapshot carries a trusted acceptance
    timestamp; retries are not first-attempt queue wait.
    """

    phase = stage if stage in _SAFE_JOB_PHASES else "unknown"
    if phase == "accept":
        safe_stage = "job_accept"
    elif phase.startswith("delivery"):
        safe_stage = "job_delivery"
    elif phase.startswith("preview") or phase == "native_first_delta":
        safe_stage = "stream"
    else:
        safe_stage = "job_generation"
    safe_outcome = "cancelled" if outcome == "cancelled" else (
        "failure" if outcome in {"failed", "pre_dispatch_retry_exhausted"} else "success"
    )
    status = {
        "claimed": "claimed",
        "deferred": "pending",
        "failed": "failed",
        "pre_dispatch_retry_exhausted": "failed",
        "cancelled": "cancelled",
    }.get(outcome)
    fields: dict[str, Any] = {
        "stage": safe_stage,
        "job_phase": phase,
        "job_id": str(job_id),
        "outcome": safe_outcome,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
    }
    if status is not None:
        fields["status"] = status
    if run_id is not None:
        fields["run_id"] = str(run_id)
    if accepted_to_claim_ms is not None:
        fields["queue_delay_ms"] = accepted_to_claim_ms
    log_metric("stage_end", **fields)


_SAFE_JOB_PHASES = frozenset(
    {
        "accept",
        "claim",
        "prepare",
        "memory",
        "gateway",
        "persist",
        "native_history",
        "native_memory_load",
        "native_memory_assemble",
        "native_model_call",
        "native_persist",
        "native_first_delta",
        "delivery_claim",
        "delivery_callback",
        "delivery_receipt",
        "delivery",
        "preview_snapshot_publish",
        "preview_started_publish",
        "preview_delta_publish",
        "preview_generation_finished_publish",
        "preview_committed_publish",
        "preview_failed_publish",
        "preview_uncertain_publish",
    }
)


def _server_request_id(value: Any) -> str:
    """Return a server-owned UUID, never a browser-selected correlation ID."""

    if isinstance(value, str):
        try:
            if str(UUID(value)) == value:
                return value
        except (TypeError, ValueError, AttributeError):
            pass
    return str(uuid4())


def _accepted_to_claim_ms(job: Any, *, now: datetime | None = None) -> int | None:
    """Return accepted-to-claim elapsed time only from an aware ledger timestamp."""

    accepted_at = getattr(job, "accepted_at", None)
    if not isinstance(accepted_at, datetime) or accepted_at.tzinfo is None:
        return None
    reference = now if now is not None else datetime.now(timezone.utc)
    if reference.tzinfo is None:
        return None
    elapsed = (reference.astimezone(timezone.utc) - accepted_at.astimezone(timezone.utc)).total_seconds() * 1000
    return max(0, int(elapsed))


def _is_meaningful_question(question: str | None) -> bool:
    """Avoid spending a title call on a greeting or an empty source event."""

    if not isinstance(question, str):
        return False
    words = [word for word in question.strip().split() if word]
    if len(words) < 3:
        return False
    normalized = " ".join(words).casefold().strip("!?.,،؛: ")
    return normalized not in {"hello", "hi", "hey", "مرحبا", "السلام عليكم", "اهلا"}


def _normalize_title(value: str) -> str | None:
    """Keep a model result within the product title contract before its CAS write."""

    if not isinstance(value, str):
        return None
    title = " ".join(value.replace("\n", " ").split()).strip(" \"'`“”‘’.,:;!؟؟")
    words = title.split()
    if not 1 <= len(words) <= 10 or len(title.encode("utf-8")) > 255:
        return None
    return title


def _summary_records(records: list[Any], char_budget: int) -> list[Any]:
    """Advance a summary watermark only across contiguous full messages."""

    selected: list[Any] = []
    used = 0
    for record in records:
        size = len(record.content)
        if size > char_budget - used:
            break
        selected.append(record)
        used += size
    return selected


def _summary_text_and_output_tokens(result: Any) -> tuple[str, int | None]:
    """Keep non-telemetry test clients compatible without fabricating usage."""

    text = getattr(result, "text", result)
    output_tokens = getattr(result, "output_tokens", None)
    return str(text), output_tokens if type(output_tokens) is int and output_tokens >= 0 else None


async def _reconcile_raven_answer_bind(llm: Any) -> None:
    """Retry durable Raven answer attribution without a second model call."""

    recorder = getattr(llm, "_model_run_recorder", None)
    reconcile = getattr(recorder, "reconcile_raven_answer_binds", None)
    if callable(reconcile):
        await reconcile(limit=1)


async def _reconcile_native_raven_answer_bind(
    llm: Any,
    *,
    owner_user_id: str,
    logical_request_id: str,
    site: str,
    channel_id: str,
    raven_reply_message_id: str,
) -> None:
    """Best-effort receipt-linked native attribution, never a model retry."""

    recorder = getattr(llm, "_model_run_recorder", None)
    reconcile = getattr(recorder, "reconcile_native_answer", None)
    if not callable(reconcile):
        return
    try:
        await reconcile(
            owner=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=()),
            logical_request_id=logical_request_id,
            native_answer=RavenMessageRef(
                owner_user_id=owner_user_id,
                site=site,
                channel_id=channel_id,
                message_id=raven_reply_message_id,
            ),
        )
    except Exception as error:
        # Receipt persistence has already committed. Leave the bounded DB
        # reconciler to repair analytics later; never redeliver or regenerate.
        LOGGER.warning("native_model_run_answer_bind_unavailable error_type=%s", type(error).__name__)


def _positive_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be numeric") from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _positive_int(name: str, default: str) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _environment_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _worker_model_client(chat_settings: Any, session_factory: Any, service_auth_settings: Any):
    """Build the worker client with the same signed Gateway policy as the API."""

    from scr.integrations.model_telemetry import SQLAlchemyModelRunRecorder
    from scr.integrations.raven_chat_service import MedMoHttpChatClient

    return MedMoHttpChatClient(
        chat_settings,
        model_run_recorder=SQLAlchemyModelRunRecorder(session_factory),
        service_auth_settings=service_auth_settings,
    )


async def run_dispatcher_from_environment() -> None:
    """Process entrypoint for the durable worker; it is never mounted in FastAPI.

    Compose or the service supervisor runs this module separately from the API.
    Both processes share only MariaDB/Redis/Gateway configuration, not an
    in-memory queue or request task.
    """

    from scr.observability import configure_observability_identity, configure_safe_namespace_logging

    configure_observability_identity(
        service_name="rag-chat-dispatcher",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("raven.job_service")

    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.integrations.raven_chat_service import (
        MedMoHttpChatClient,
        RavenChatService,
        RavenChatServiceSettings,
        RavenChatStore,
        RedisLeaseManager,
    )
    from scr.integrations.model_telemetry import SQLAlchemyModelRunRecorder
    from scr.integrations.raven_persistence import RavenPersistenceAdapter, RavenPersistenceSettings, SQLAlchemyRavenChatCrud
    from scr.integrations.raven_job_contract import RavenDeliverySettings
    from scr.integrations.streaming import RavenStreamPublisher, RavenStreamSettings, RedisRavenStreamEventStore
    from scr.shared.service_auth import ServiceAuthSettings

    if _environment_bool("RAVEN_NATIVE_PERSISTENCE_ENABLED", False):
        # Native composition has its own bridge-evidence port and claims only
        # native jobs.  It never falls through to this legacy dispatcher.
        await run_native_dispatcher_from_environment()
        return

    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth_settings = ServiceAuthSettings.from_environment()
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    leases = RedisLeaseManager(chat_settings.redis_url)
    llm = _worker_model_client(chat_settings, session_factory, service_auth_settings)
    crud = SQLAlchemyRavenChatCrud(session_factory)
    adapter = RavenPersistenceAdapter(
        settings=RavenPersistenceSettings(site=chat_settings.site),
        crud=crud,
        ownership_verifier=lambda **_: True,
    )
    chat = RavenChatService(
        adapter=adapter,
        store=RavenChatStore(crud, model_used=chat_settings.medmo_model),
        llm=llm,
        leases=leases,
        settings=chat_settings,
    )
    runtime_settings = RavenJobRuntimeSettings.from_environment()
    if runtime_settings.generation_lease_seconds <= chat_settings.request_timeout_seconds + 5:
        raise ValueError("RAVEN_JOB_GENERATION_LEASE_SECONDS must exceed Raven chat request timeout by at least 5 seconds")
    # Refuse an old schema before polling: no model call may begin without the
    # durable job fence and callback receipt columns.
    await anyio.to_thread.run_sync(crud.verify_schema)
    delivery = RavenBridgeDeliveryClient(
        RavenDeliverySettings.from_environment(),
        service_auth_settings=service_auth_settings,
        site=chat_settings.site,
    )
    stream_settings = RavenStreamSettings.from_environment()
    stream_store = RedisRavenStreamEventStore(stream_settings) if stream_settings.enabled else None
    if stream_store is not None:
        # Enabled streaming is intentionally fail-closed at process startup;
        # once the worker is running, preview publishing remains nonfatal.
        await stream_store.ping()
    dispatcher = RavenJobDispatcher(
        session_factory=session_factory,
        chat_service=chat,
        delivery_client=delivery,
        settings=runtime_settings,
        stream_publisher=RavenStreamPublisher(stream_store) if stream_store is not None else None,
    )
    try:
        await dispatcher.run_forever()
    finally:
        await delivery.close()
        if stream_store is not None:
            await stream_store.close()
        await llm.close()
        await leases.close()


async def run_native_dispatcher_from_environment() -> None:
    """Run only native Raven jobs with the callback-token evidence reader.

    The worker owns no Frappe credential or browser identity.  It reconstructs
    the explicit reader from the same private callback configuration as the
    API, claims ``chat_id IS NULL`` jobs only, and closes every client before
    returning a connection to its pool.
    """

    from scr.observability import configure_observability_identity, configure_safe_namespace_logging

    configure_observability_identity(
        service_name="rag-chat-dispatcher",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("raven.job_service")

    if not _environment_bool("RAVEN_NATIVE_PERSISTENCE_ENABLED", False):
        raise RuntimeError("native dispatcher is disabled")

    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.integrations.frappe_native_reader import build_native_raven_runtime_ports
    from scr.integrations.model_telemetry import SQLAlchemyModelRunRecorder
    from scr.integrations.raven_chat_service import (
        MedMoHttpChatClient,
        RavenChatService,
        RavenChatServiceSettings,
        RavenChatStore,
        RedisLeaseManager,
    )
    from scr.integrations.raven_persistence import (
        RavenPersistenceAdapter,
        RavenPersistenceSettings,
        SQLAlchemyRavenChatCrud,
    )
    from scr.integrations.raven_job_contract import RavenDeliverySettings
    from scr.integrations.streaming import RavenStreamPublisher, RavenStreamSettings, RedisRavenStreamEventStore
    from scr.shared.service_auth import ServiceAuthSettings

    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth_settings = ServiceAuthSettings.from_environment()
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    leases = RedisLeaseManager(chat_settings.redis_url)
    llm = _worker_model_client(chat_settings, session_factory, service_auth_settings)
    delivery: RavenBridgeDeliveryClient | None = None
    stream_store = None
    ports = None
    try:
        crud = SQLAlchemyRavenChatCrud(session_factory)
        adapter = RavenPersistenceAdapter(
            settings=RavenPersistenceSettings(site=chat_settings.site),
            crud=crud,
            # Native jobs are independently authorized by the bridge reader;
            # this adapter is retained only for shared chat-model plumbing.
            ownership_verifier=lambda **_: True,
        )
        chat = RavenChatService(
            adapter=adapter,
            store=RavenChatStore(crud, model_used=chat_settings.medmo_model),
            llm=llm,
            leases=leases,
            settings=chat_settings,
        )
        runtime_settings = RavenJobRuntimeSettings.from_environment()
        if runtime_settings.generation_lease_seconds <= chat_settings.request_timeout_seconds + 5:
            raise ValueError("RAVEN_JOB_GENERATION_LEASE_SECONDS must exceed Raven chat request timeout by at least 5 seconds")
        await anyio.to_thread.run_sync(crud.verify_schema)
        delivery_settings = RavenDeliverySettings.from_environment()
        ports = build_native_raven_runtime_ports(
            site=chat_settings.site,
            delivery_settings=delivery_settings,
            service_auth_settings=service_auth_settings,
        )
        delivery = RavenBridgeDeliveryClient(
            delivery_settings,
            service_auth_settings=service_auth_settings,
            site=chat_settings.site,
        )
        stream_settings = RavenStreamSettings.from_environment()
        stream_store = RedisRavenStreamEventStore(stream_settings) if stream_settings.enabled else None
        if stream_store is not None:
            await stream_store.ping()
        dispatcher = create_native_raven_dispatcher(
            session_factory=session_factory,
            chat_service=chat,
            delivery_client=delivery,
            settings=runtime_settings,
            history_provider=ports.history_provider,
            stream_publisher=RavenStreamPublisher(stream_store) if stream_store is not None else None,
        )
        await dispatcher.run_forever()
    finally:
        await _close_native_runner_resources(
            delivery=delivery,
            stream_store=stream_store,
            ports=ports,
            llm=llm,
            leases=leases,
        )


async def _close_native_runner_resources(*, delivery: Any, stream_store: Any, ports: Any, llm: Any, leases: Any) -> None:
    """Close every native-runner resource even when an earlier close fails."""

    try:
        if delivery is not None:
            await delivery.close()
    finally:
        try:
            if stream_store is not None:
                await stream_store.close()
        finally:
            try:
                if ports is not None:
                    ports.close()
            finally:
                try:
                    await llm.close()
                finally:
                    await leases.close()
