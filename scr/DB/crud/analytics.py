"""Short-transaction, owner-scoped persistence for chat analytics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Sequence
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, case, cast, false, func, literal, literal_column, or_, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.stores.access.backend_client import StudentAccessContext

from ..models.base import utc_now
from ..models.chat import Chat
from ..models.chat_event import ChatEvent
from ..models.message_feedback import MessageFeedback
from ..models.messages import Message
from ..models.model_run import ModelRun
from ..models.rag_chat_job import RagChatJob
from ..models.retrieval_result import RetrievalResult
from ..models.training_example import TrainingExample
from ..schemas.analytics import (
    ChatEventCreate,
    MessageFeedbackUpsert,
    ModelRunFinish,
    ModelRunStart,
    RetrievalResultCreate,
    TrainingExampleDraftCreate,
    TrainingExampleEdit,
    TrainingExampleReview,
)
from ..validation import (
    VALID_MODEL_RUN_REVIEW_STATES,
    validate_access_user_id,
    validate_analytics_choice,
    validate_analytics_identifier,
    validate_dev_session_digest,
    validate_uuid,
)
from .chat import ChatNotFound
from .raven_provenance import canonical_raven_provenance_key
from ..schemas.raven_provenance import RavenMessageRef
from .dev_session import DevSessionOwner


# A browser may be suspended without sending blur/close for a long time.  A
# server-received pair beyond this bound is not evidence of active reading.
_MAX_OBSERVED_FOCUS_SECONDS = 4 * 60 * 60


class AnalyticsConflict(ValueError):
    """An idempotency key or immutable analytics binding conflicts."""


class AnalyticsNotFound(PermissionError):
    """An analytics source is absent or inaccessible in the trusted chat."""


class AnalyticsRateLimited(ValueError):
    """The server-side event allowance for one chat bucket is exhausted."""


@dataclass(frozen=True)
class ChatEventRecord:
    status: str
    event_id: UUID | None


@dataclass(frozen=True)
class ChatAnalyticsMetrics:
    """One retained native conversation aggregate; no UUID projection is invented."""

    source: str
    chat_id: UUID | None
    raven_site: str | None
    raven_channel_id: str | None
    event_count: int
    open_count: int
    active_sessions: int
    question_count: int
    legacy_question_count: int
    native_accepted_question_count: int
    model_run_count: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class ActivityBucket:
    started_at: datetime | str
    event_count: int
    active_sessions: int


@dataclass(frozen=True)
class AnalyticsSummary:
    event_count: int
    open_count: int
    active_sessions: int
    observed_focus_seconds: int
    focus_pair_count: int
    focus_unmatched_count: int
    question_count: int
    legacy_question_count: int
    native_accepted_question_count: int
    model_run_count: int
    succeeded_run_count: int
    failed_run_count: int
    uncertain_run_count: int
    started_run_count: int
    cancelled_run_count: int
    known_usage_run_count: int
    unknown_usage_run_count: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    input_tokens_unknown_count: int
    output_tokens_unknown_count: int
    total_tokens_unknown_count: int
    latency_count: int
    average_latency_ms: float | None


@dataclass(frozen=True)
class TrainingExampleCursor:
    created_at: datetime
    example_id: UUID


class AnalyticsRepository:
    """Repositories never commit; callers keep each database write transaction short."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def start_model_run(self, *, owner: StudentAccessContext | DevSessionOwner, payload: ModelRunStart) -> ModelRun:
        """Persist the pre-dispatch run for exactly one legacy or native source."""
        native = payload.native_ref
        if native is None:
            assert payload.chat_id is not None
            self._owned_chat(owner, payload.chat_id)
            allowed_roles = ("user", "assistant") if payload.invocation_kind == "summary" else ("user",)
            self._assert_message(payload.triggering_message_id, payload.chat_id, allowed_roles)
        else:
            self._assert_native_owner(owner, native)
        existing = self._session.get(ModelRun, payload.run_id)
        if existing is not None:
            self._assert_same_start(existing, payload)
            return existing
        native_key = (
            canonical_raven_provenance_key(
                record_type="model_run",
                values=(
                    native.owner_user_id, native.site, native.channel_id,
                    native.message_id, str(payload.native_source_revision), str(payload.run_id),
                ),
            )
            if native is not None else None
        )
        run = ModelRun(
            id=payload.run_id,
            chat_id=payload.chat_id,
            raven_owner_user_id=native.owner_user_id if native else None,
            raven_site=native.site if native else None,
            raven_channel_id=native.channel_id if native else None,
            raven_triggering_message_id=native.message_id if native else None,
            raven_source_revision=payload.native_source_revision if native else None,
            raven_provenance_key=native_key,
            triggering_message_id=payload.triggering_message_id,
            logical_request_id=payload.logical_request_id,
            invocation_kind=payload.invocation_kind,
            outcome="started",
            provider=payload.provider,
            configured_model=payload.configured_model,
            prompt_version=payload.prompt_version,
            prompt_messages=([message.model_dump(mode="json") for message in payload.prompt_messages]
                             if payload.prompt_messages is not None else None),
            request_parameters=(payload.request_parameters.model_dump(mode="json")
                                if payload.request_parameters is not None else None),
            input_attachment=(payload.input_attachment.model_dump(mode="json")
                              if payload.input_attachment is not None else None),
        )
        self._session.add(run)
        return run

    def finish_model_run(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        run_id: UUID,
        payload: ModelRunFinish,
        native_ref: RavenMessageRef | None = None,
        native_source_revision: int = 0,
    ) -> ModelRun:
        validate_uuid(run_id, "run_id")
        run = self._session.scalar(select(ModelRun).where(ModelRun.id == run_id).with_for_update())
        if run is None:
            raise AnalyticsNotFound("model run is not accessible")
        # Keep ModelRun -> Chat ordering for projection rows. Native rows have
        # no fabricated Chat and are authorized from their complete provenance.
        chat = self._owned_chat(owner, run.chat_id, lock=True) if run.chat_id is not None else None
        if run.chat_id is None:
            self._assert_native_run_owner(owner, run)
            if native_ref is None:
                raise AnalyticsNotFound("verified native source is required to finish this run")
            if (run.raven_owner_user_id, run.raven_site, run.raven_channel_id, run.raven_triggering_message_id, run.raven_source_revision) != (
                native_ref.owner_user_id, native_ref.site, native_ref.channel_id, native_ref.message_id, native_source_revision,
            ):
                raise AnalyticsNotFound("native source does not match this model run")
        elif native_ref is not None:
            raise AnalyticsConflict("legacy model run cannot carry native provenance")
        if run.outcome != "started":
            self._assert_same_finish(run, payload)
            return run
        run.outcome = payload.outcome
        run.gateway_request_id = payload.gateway_request_id
        run.upstream_http_status = payload.upstream_http_status
        run.failure_kind = payload.failure_kind
        run.returned_model = payload.returned_model
        run.completed_at = _database_utc(payload.completed_at or utc_now())
        run.latency_ms = payload.latency_ms
        run.input_tokens = payload.input_tokens
        run.output_tokens = payload.output_tokens
        run.total_tokens = payload.total_tokens
        run.cached_tokens = payload.cached_tokens
        run.usage_source = payload.usage_source
        run.finish_reason = payload.finish_reason
        if payload.total_tokens is not None and chat is not None:
            chat.total_tokens_used += payload.total_tokens
        return run

    def finalize_model_run_answer(
        self, *, owner: StudentAccessContext | DevSessionOwner, run_id: UUID, answer_message_id: UUID
    ) -> ModelRun:
        """Bind a committed reply after terminal usage was already accounted."""

        validate_uuid(run_id, "run_id")
        run = self._session.scalar(select(ModelRun).where(ModelRun.id == run_id).with_for_update())
        if run is None:
            raise AnalyticsNotFound("model run is not accessible")
        self._owned_chat(owner, run.chat_id, lock=True)
        self._message(answer_message_id, run.chat_id, "assistant", lock=True)
        if run.outcome != "succeeded":
            raise AnalyticsConflict("only a succeeded run can bind an assistant reply")
        if run.answer_message_id is not None and run.answer_message_id != answer_message_id:
            raise AnalyticsConflict("model run is already bound to another assistant reply")
        if run.answer_message_id == answer_message_id:
            return run
        run.answer_message_id = answer_message_id
        return run

    def bind_model_run_answer(
        self, *, owner: StudentAccessContext | DevSessionOwner, run_id: UUID, answer_message_id: UUID
    ) -> ModelRun:
        """Compatibility name for callers that have not moved to ``finalize``."""

        return self.finalize_model_run_answer(
            owner=owner, run_id=run_id, answer_message_id=answer_message_id
        )

    def bind_native_model_run_answer(
        self,
        *,
        owner: StudentAccessContext,
        run_id: UUID,
        native_answer: RavenMessageRef,
    ) -> ModelRun:
        """Bind only the callback-confirmed Raven answer reference.

        This is idempotent for the same native reply and never invents a
        projected Message UUID.
        """
        validate_uuid(run_id, "run_id")
        run = self._session.scalar(select(ModelRun).where(ModelRun.id == run_id).with_for_update())
        if run is None or run.chat_id is not None:
            raise AnalyticsNotFound("native model run is not accessible")
        self._assert_native_run_owner(owner, run)
        if (run.raven_owner_user_id, run.raven_site, run.raven_channel_id) != (
            native_answer.owner_user_id, native_answer.site, native_answer.channel_id,
        ):
            raise AnalyticsNotFound("native answer does not belong to this run")
        if run.outcome != "succeeded":
            raise AnalyticsConflict("only a succeeded native run can bind a callback receipt")
        if run.raven_answer_message_id is not None and run.raven_answer_message_id != native_answer.message_id:
            raise AnalyticsConflict("native model run is already bound to another answer")
        run.raven_answer_message_id = native_answer.message_id
        return run

    def reconcile_native_answer_run(
        self, *, owner: StudentAccessContext, logical_request_id: str, native_answer: RavenMessageRef
    ) -> ModelRun | None:
        """Bind exactly the callback receipt's succeeded answer run, never a guess."""
        try:
            job_id = UUID(logical_request_id)
        except (TypeError, ValueError):
            raise AnalyticsConflict("native logical request ID must be a job UUID") from None
        job = self._session.get(RagChatJob, job_id)
        if (
            job is None or job.kind != "answer" or job.chat_id is not None
            or job.owner_user_id != native_answer.owner_user_id or job.site != native_answer.site
            or job.channel_id != native_answer.channel_id
            or job.state != "delivered"
            or job.raven_reply_message_id != native_answer.message_id
        ):
            raise AnalyticsNotFound("native delivery receipt does not match a durable answer job")
        runs = list(self._session.scalars(
            select(ModelRun).where(
                ModelRun.chat_id.is_(None),
                ModelRun.logical_request_id == logical_request_id,
                ModelRun.invocation_kind == "answer",
                ModelRun.outcome == "succeeded",
                ModelRun.raven_owner_user_id == native_answer.owner_user_id,
                ModelRun.raven_site == native_answer.site,
                ModelRun.raven_channel_id == native_answer.channel_id,
                ModelRun.raven_triggering_message_id == job.question_message_id,
                ModelRun.raven_source_revision == job.source_revision,
            ).with_for_update()
        ))
        if not runs:
            return None
        if len(runs) != 1:
            raise AnalyticsConflict("native logical request ID has ambiguous succeeded runs")
        return self.bind_native_model_run_answer(owner=owner, run_id=runs[0].id, native_answer=native_answer)

    def reconcile_unbound_raven_answer_runs(
        self, *, limit: int = 100, native_only: bool | None = None
    ) -> int:
        """Repair committed Raven replies without issuing another model request.

        Only jobs whose deterministic persisted answer is already recorded are
        eligible. Local anonymous runs intentionally do not enter this scan:
        they have no durable job binding from which an answer can be inferred.
        """

        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if native_only is not None and not isinstance(native_only, bool):
            raise ValueError("native_only must be a boolean or None")
        legacy_candidate = and_(
            ModelRun.chat_id.is_not(None),
            ModelRun.answer_message_id.is_(None),
            RagChatJob.chat_id.is_not(None),
            RagChatJob.answer_message_id.is_not(None),
        )
        native_candidate = and_(
            ModelRun.chat_id.is_(None),
            ModelRun.raven_answer_message_id.is_(None),
            RagChatJob.chat_id.is_(None),
            RagChatJob.state == "delivered",
            RagChatJob.raven_reply_message_id.is_not(None),
        )
        candidate_scope = (
            native_candidate if native_only is True else legacy_candidate if native_only is False
            else or_(legacy_candidate, native_candidate)
        )
        candidates = list(
            self._session.scalars(
                select(ModelRun)
                .join(
                    RagChatJob,
                    cast(RagChatJob.id, String(36))
                    == ModelRun.logical_request_id,
                )
                .where(
                    ModelRun.invocation_kind == "answer",
                    ModelRun.outcome == "succeeded",
                    ModelRun.logical_request_id.is_not(None),
                    candidate_scope,
                )
                .order_by(ModelRun.completed_at.asc(), ModelRun.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        repaired = 0
        for run in candidates:
            try:
                job_id = UUID(run.logical_request_id or "")
            except ValueError:
                continue
            try:
                # One stale/conflicting receipt must not roll back another
                # valid repair selected by this bounded maintenance pass.
                with self._session.begin_nested():
                    job = self._session.get(RagChatJob, job_id)
                    if job is None or job.kind != "answer":
                        continue
                    owner = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
                    if job.chat_id is None:
                        if job.state != "delivered" or not all((job.site, job.channel_id, job.raven_reply_message_id)):
                            continue
                        native_answer = RavenMessageRef(
                            owner_user_id=job.owner_user_id,
                            site=job.site,
                            channel_id=job.channel_id,
                            message_id=job.raven_reply_message_id,
                        )
                        bound = self.reconcile_native_answer_run(
                            owner=owner,
                            logical_request_id=run.logical_request_id or "",
                            native_answer=native_answer,
                        )
                        if bound is None:
                            continue
                    else:
                        if job.chat_id != run.chat_id or job.answer_message_id is None:
                            continue
                        self.finalize_model_run_answer(
                            owner=owner,
                            run_id=run.id,
                            answer_message_id=job.answer_message_id,
                        )
                    repaired += 1
            except (AnalyticsConflict, AnalyticsNotFound):
                continue
        return repaired

    def unresolved_answer_run(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        chat_id: UUID,
        triggering_message_id: UUID,
        logical_request_id: str,
    ) -> str | None:
        """Return a blocking lifecycle state for the exact source replay key.

        Failed pre-dispatch admissions are deliberately absent from this query,
        so callers may create a fresh run only for that proven-safe case.
        Successful runs without a reply stay blocking because an answer may
        have been committed while the bind transaction was interrupted.
        """

        self._owned_chat(owner, chat_id)
        self._assert_message(triggering_message_id, chat_id, ("user",))
        run = self._session.scalar(
            select(ModelRun)
            .where(
                ModelRun.chat_id == chat_id,
                ModelRun.triggering_message_id == triggering_message_id,
                ModelRun.logical_request_id == logical_request_id,
                ModelRun.invocation_kind == "answer",
                or_(
                    ModelRun.outcome.in_(("started", "uncertain")),
                    and_(ModelRun.outcome == "succeeded", ModelRun.answer_message_id.is_(None)),
                    and_(
                        ModelRun.outcome == "failed",
                        or_(
                            ModelRun.failure_kind.is_(None),
                            ModelRun.failure_kind != "gateway_admission_rejected",
                        ),
                    ),
                ),
            )
            .order_by(ModelRun.started_at.desc(), ModelRun.id.desc())
            .limit(1)
        )
        return run.outcome if run is not None else None

    def record_chat_event(
        self, *, owner: StudentAccessContext | DevSessionOwner, payload: ChatEventCreate
    ) -> ChatEventRecord:
        self._owned_chat(owner, payload.chat_id, lock=True)
        existing = self._session.get(ChatEvent, payload.event_id)
        if existing is not None:
            if (existing.chat_id, existing.ui_session_id, existing.event_type) != (
                payload.chat_id, payload.ui_session_id, payload.event_type,
            ):
                raise AnalyticsConflict("event ID is already bound to different data")
            return ChatEventRecord(status="deduplicated", event_id=existing.id)
        now = utc_now()
        bucket = _event_bucket(now)
        duplicate = self._session.scalar(
            select(ChatEvent).where(
                ChatEvent.chat_id == payload.chat_id,
                ChatEvent.ui_session_id == payload.ui_session_id,
                ChatEvent.event_type == payload.event_type,
                ChatEvent.bucket_started_at == bucket,
            )
        )
        if duplicate is not None:
            return ChatEventRecord(status="deduplicated", event_id=duplicate.id)
        count = self._session.scalar(
            select(func.count()).select_from(ChatEvent).where(
                ChatEvent.chat_id == payload.chat_id,
                ChatEvent.bucket_started_at == bucket,
            )
        )
        if count is not None and count >= 8:
            raise AnalyticsRateLimited("chat event rate limit exceeded")
        event = ChatEvent(
            id=payload.event_id,
            chat_id=payload.chat_id,
            ui_session_id=payload.ui_session_id,
            event_type=payload.event_type,
            bucket_started_at=bucket,
            received_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(event)
                self._session.flush()
        except IntegrityError:
            duplicate = self._session.scalar(
                select(ChatEvent).where(
                    ChatEvent.chat_id == payload.chat_id,
                    ChatEvent.ui_session_id == payload.ui_session_id,
                    ChatEvent.event_type == payload.event_type,
                    ChatEvent.bucket_started_at == bucket,
                ).with_for_update()
            )
            if duplicate is None:
                raise
            return ChatEventRecord(status="deduplicated", event_id=duplicate.id)
        return ChatEventRecord(status="recorded", event_id=event.id)

    def record_retrieval_results(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        chat_id: UUID,
        retrieval_request_id: UUID,
        model_run_id: UUID | None,
        results: Sequence[RetrievalResultCreate],
    ) -> tuple[RetrievalResult, ...]:
        self._owned_chat(owner, chat_id)
        validate_uuid(retrieval_request_id, "retrieval_request_id")
        if not results:
            return ()
        if model_run_id is not None:
            validate_uuid(model_run_id, "model_run_id")
            run = self._session.get(ModelRun, model_run_id)
            if run is None or run.chat_id != chat_id:
                raise AnalyticsNotFound("model run is not accessible in this chat")
        recorded: list[RetrievalResult] = []
        for result in results:
            self._assert_message(result.query_message_id, chat_id, "user")
            existing = self._session.get(RetrievalResult, result.result_id)
            if existing is not None:
                self._assert_same_retrieval(existing, chat_id, retrieval_request_id, model_run_id, result)
                recorded.append(existing)
                continue
            row = RetrievalResult(
                id=result.result_id,
                chat_id=chat_id,
                query_message_id=result.query_message_id,
                retrieval_request_id=retrieval_request_id,
                model_run_id=model_run_id,
                provider=result.provider,
                collection_name=result.collection_name,
                document_id=result.document_id,
                chunk_id=result.chunk_id,
                selected_rank=result.selected_rank,
                vector_score=result.vector_score,
                reranker_score=result.reranker_score,
            )
            self._session.add(row)
            recorded.append(row)
        return tuple(recorded)

    def set_message_feedback(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        payload: MessageFeedbackUpsert,
    ) -> MessageFeedback | None:
        self._owned_chat(owner, payload.chat_id)
        message = self._message(payload.message_id, payload.chat_id, "assistant", lock=True)
        existing = self._session.scalar(
            select(MessageFeedback).where(MessageFeedback.message_id == payload.message_id).with_for_update()
        )
        if _is_empty_feedback(payload):
            message.feedback = None
            if existing is not None:
                self._session.delete(existing)
            return None
        if existing is None:
            existing = MessageFeedback(chat_id=payload.chat_id, message_id=payload.message_id)
            self._session.add(existing)
        existing.feedback = payload.feedback
        existing.reason_code = payload.reason_code
        existing.detail = payload.detail
        existing.suggested_answer = payload.suggested_answer
        message.feedback = payload.feedback
        return existing

    def create_training_draft(self, *, payload: TrainingExampleDraftCreate) -> TrainingExample:
        self._chat(payload.chat_id)
        question = self._message(payload.question_message_id, payload.chat_id, "user")
        answer = self._message(payload.answer_message_id, payload.chat_id, "assistant", lock=True)
        self._assert_training_run(
            payload.model_run_id, payload.chat_id, payload.question_message_id, payload.answer_message_id
        )
        feedback = self._assert_training_feedback(payload.source_feedback_id, payload.chat_id, payload.answer_message_id)
        if payload.use_suggested_answer and (feedback is None or not feedback.suggested_answer):
            raise AnalyticsConflict("a selected feedback correction is required")
        existing = self._session.scalar(
            select(TrainingExample).where(TrainingExample.answer_message_id == payload.answer_message_id).with_for_update()
        )
        completion = feedback.suggested_answer if payload.use_suggested_answer else answer.content
        if existing is not None:
            self._assert_same_training_draft(existing, payload, question.content, completion)
            return existing
        example = TrainingExample(
            chat_id=payload.chat_id,
            question_message_id=payload.question_message_id,
            answer_message_id=payload.answer_message_id,
            source_feedback_id=payload.source_feedback_id,
            model_run_id=payload.model_run_id,
            prompt_snapshot=question.content,
            completion_snapshot=completion,
            dataset_version=payload.dataset_version,
            eligible=False,
            review_state="pending",
        )
        self._session.add(example)
        return example

    def review_training_example(
        self, *, example_id: UUID, reviewer_user_id: str, payload: TrainingExampleReview
    ) -> TrainingExample:
        validate_uuid(example_id, "example_id")
        reviewer = validate_access_user_id(reviewer_user_id)
        example = self._session.scalar(select(TrainingExample).where(TrainingExample.id == example_id).with_for_update())
        if example is None:
            raise AnalyticsNotFound("training example is not available")
        if example.review_version != payload.expected_review_version:
            raise AnalyticsConflict("training example review is out of date")
        example.review_state = payload.review_state
        example.eligible = payload.review_state == "approved"
        example.reviewer_user_id = reviewer
        example.reviewed_at = utc_now()
        example.review_version += 1
        return example

    def edit_training_draft(self, *, example_id: UUID, payload: TrainingExampleEdit) -> TrainingExample:
        """Invalidate a reviewed target correction for a fresh human decision.

        The canonical question and dataset version remain immutable; only the
        curated completion can be corrected after a rejected or wrong review.
        """

        validate_uuid(example_id, "example_id")
        example = self._session.scalar(select(TrainingExample).where(TrainingExample.id == example_id).with_for_update())
        if example is None:
            raise AnalyticsNotFound("training example is not available")
        if example.review_version != payload.expected_review_version:
            raise AnalyticsConflict("training example review is out of date")
        example.completion_snapshot = payload.completion_snapshot
        example.review_state = "pending"
        example.eligible = False
        example.reviewer_user_id = None
        example.reviewed_at = None
        example.review_version += 1
        return example

    def aggregate_owned_chat_metrics(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        start_at: datetime,
        end_at: datetime,
        limit: int,
    ) -> tuple[ChatAnalyticsMetrics, ...]:
        """Return bounded native conversation metrics after projection retirement.

        The current schema has no ``chats`` or ``messages`` table. Native
        conversation keys are therefore the authoritative owner/site/channel
        provenance, never a fabricated UUID. Development-session records have
        no native Raven provenance and return no rows here.
        """
        start, end = _analytics_window(start_at, end_at, limit)
        if isinstance(owner, DevSessionOwner):
            return ()
        user_id = validate_access_user_id(owner.user_id)
        event_keys = select(
            ChatEvent.raven_site.label("site"), ChatEvent.raven_channel_id.label("channel")
        ).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        )
        job_keys = select(
            RagChatJob.site.label("site"), RagChatJob.channel_id.label("channel")
        ).where(
            RagChatJob.chat_id.is_(None), RagChatJob.owner_user_id == user_id,
            RagChatJob.kind == "answer", RagChatJob.accepted_at >= start, RagChatJob.accepted_at < end,
        )
        run_keys = select(
            ModelRun.raven_site.label("site"), ModelRun.raven_channel_id.label("channel")
        ).where(
            ModelRun.chat_id.is_(None), ModelRun.raven_owner_user_id == user_id,
            ModelRun.started_at >= start, ModelRun.started_at < end,
        )
        keys = union_all(event_keys, job_keys, run_keys).subquery("native_analytics_keys")
        conversations = select(keys.c.site, keys.c.channel).where(
            keys.c.site.is_not(None), keys.c.channel.is_not(None)
        ).group_by(keys.c.site, keys.c.channel).subquery("native_analytics_conversations")
        events = select(func.count()).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        opens = select(func.count()).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.event_type == "open", ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        sessions = select(func.count(func.distinct(ChatEvent.ui_session_id))).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        questions = select(func.count()).where(
            RagChatJob.chat_id.is_(None), RagChatJob.owner_user_id == user_id,
            RagChatJob.site == conversations.c.site, RagChatJob.channel_id == conversations.c.channel,
            RagChatJob.kind == "answer", RagChatJob.accepted_at >= start, RagChatJob.accepted_at < end,
        ).scalar_subquery()
        runs = select(func.count()).where(
            ModelRun.chat_id.is_(None), ModelRun.raven_owner_user_id == user_id,
            ModelRun.raven_site == conversations.c.site, ModelRun.raven_channel_id == conversations.c.channel,
            ModelRun.started_at >= start, ModelRun.started_at < end,
        ).scalar_subquery()
        input_tokens = select(func.sum(ModelRun.input_tokens)).where(
            ModelRun.chat_id.is_(None), ModelRun.raven_owner_user_id == user_id,
            ModelRun.raven_site == conversations.c.site, ModelRun.raven_channel_id == conversations.c.channel,
            ModelRun.started_at >= start, ModelRun.started_at < end,
        ).scalar_subquery()
        output_tokens = select(func.sum(ModelRun.output_tokens)).where(
            ModelRun.chat_id.is_(None), ModelRun.raven_owner_user_id == user_id,
            ModelRun.raven_site == conversations.c.site, ModelRun.raven_channel_id == conversations.c.channel,
            ModelRun.started_at >= start, ModelRun.started_at < end,
        ).scalar_subquery()
        total_tokens = select(func.sum(ModelRun.total_tokens)).where(
            ModelRun.chat_id.is_(None), ModelRun.raven_owner_user_id == user_id,
            ModelRun.raven_site == conversations.c.site, ModelRun.raven_channel_id == conversations.c.channel,
            ModelRun.started_at >= start, ModelRun.started_at < end,
        ).scalar_subquery()
        rows = self._session.execute(
            select(
                literal("native"), literal(None), conversations.c.site, conversations.c.channel,
                events, opens, sessions, questions, literal(0), questions, runs,
                input_tokens, output_tokens, total_tokens,
            ).order_by(conversations.c.site.asc(), conversations.c.channel.asc()).limit(limit)
        ).all()
        return tuple(ChatAnalyticsMetrics(*row) for row in rows)

    def aggregate_summary(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ) -> AnalyticsSummary:
        """Aggregate retained native provenance without querying retired projections."""
        start, end = _analytics_window(start_at, end_at, 1)
        if end - start > timedelta(days=31):
            raise ValueError("summary window must not exceed 31 days")
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        session_rows = (
            select(
                event_rows.c.scope_kind, event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site, event_rows.c.raven_channel_id, event_rows.c.ui_session_id,
            )
            .group_by(
                event_rows.c.scope_kind, event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site, event_rows.c.raven_channel_id, event_rows.c.ui_session_id,
            )
            .subquery("analytics_event_sessions")
        )
        event_row = self._session.execute(
            select(
                func.count().label("event_count"),
                func.sum(case((event_rows.c.event_type == "open", 1), else_=0)).label("open_count"),
                select(func.count()).select_from(session_rows).scalar_subquery().label("active_sessions"),
            ).select_from(event_rows)
        ).one()
        focus_row = self._aggregate_observed_focus(owner=owner, start_at=start, end_at=end)
        native_question_row = self._session.execute(
            select(func.count().label("question_count")).select_from(RagChatJob).where(
                RagChatJob.kind == "answer", RagChatJob.chat_id.is_(None),
                RagChatJob.accepted_at >= start, RagChatJob.accepted_at < end,
                *self._native_job_owner_scope(owner),
            )
        ).one()
        native_run_row = self._session.execute(
            self._model_run_aggregate_statement(
                ModelRun.chat_id.is_(None),
                (ModelRun.started_at >= start, ModelRun.started_at < end, *self._native_run_owner_scope(owner)),
                join_chat=False,
            )
        ).one()
        run_fields = (
            "model_run_count", "succeeded_run_count", "failed_run_count", "uncertain_run_count",
            "started_run_count", "cancelled_run_count", "known_usage_run_count", "unknown_usage_run_count",
            "input_tokens_unknown_count", "output_tokens_unknown_count", "total_tokens_unknown_count", "latency_count",
        )
        return AnalyticsSummary(
            event_count=int(event_row.event_count or 0),
            open_count=int(event_row.open_count or 0),
            active_sessions=int(event_row.active_sessions or 0),
            observed_focus_seconds=int(focus_row.observed_focus_seconds or 0),
            focus_pair_count=int(focus_row.focus_pair_count or 0),
            focus_unmatched_count=int(focus_row.focus_unmatched_count or 0),
            question_count=int(native_question_row.question_count or 0),
            legacy_question_count=0,
            native_accepted_question_count=int(native_question_row.question_count or 0),
            **{field: int(getattr(native_run_row, field) or 0) for field in run_fields},
            input_tokens=_optional_int(native_run_row.input_tokens),
            output_tokens=_optional_int(native_run_row.output_tokens),
            total_tokens=_optional_int(native_run_row.total_tokens),
            average_latency_ms=(float(native_run_row.average_latency_ms) if native_run_row.average_latency_ms is not None else None),
        )

    @staticmethod
    def _model_run_aggregate_statement(provenance_condition, scope, *, join_chat: bool):
        known_usage = ModelRun.usage_source.in_(("upstream_reported", "gateway_reported"))
        unknown_usage = or_(ModelRun.usage_source.is_(None), ModelRun.usage_source == "unavailable")
        statement = select(
            func.count().label("model_run_count"),
            func.sum(case((ModelRun.outcome == "succeeded", 1), else_=0)).label("succeeded_run_count"),
            func.sum(case((ModelRun.outcome == "failed", 1), else_=0)).label("failed_run_count"),
            func.sum(case((ModelRun.outcome == "uncertain", 1), else_=0)).label("uncertain_run_count"),
            func.sum(case((ModelRun.outcome == "started", 1), else_=0)).label("started_run_count"),
            func.sum(case((ModelRun.outcome == "cancelled", 1), else_=0)).label("cancelled_run_count"),
            func.sum(case((known_usage, 1), else_=0)).label("known_usage_run_count"),
            func.sum(case((unknown_usage, 1), else_=0)).label("unknown_usage_run_count"),
            func.sum(ModelRun.input_tokens).label("input_tokens"),
            func.sum(ModelRun.output_tokens).label("output_tokens"),
            func.sum(ModelRun.total_tokens).label("total_tokens"),
            func.sum(case((ModelRun.input_tokens.is_(None), 1), else_=0)).label("input_tokens_unknown_count"),
            func.sum(case((ModelRun.output_tokens.is_(None), 1), else_=0)).label("output_tokens_unknown_count"),
            func.sum(case((ModelRun.total_tokens.is_(None), 1), else_=0)).label("total_tokens_unknown_count"),
            func.count(ModelRun.latency_ms).label("latency_count"),
            func.avg(ModelRun.latency_ms).label("average_latency_ms"),
        ).select_from(ModelRun)
        if join_chat:
            statement = statement.join(Chat, Chat.id == ModelRun.chat_id)
        return statement.where(provenance_condition, *scope)

    @staticmethod
    def _native_run_owner_scope(owner: StudentAccessContext | DevSessionOwner | None):
        if owner is None:
            return ()
        if isinstance(owner, DevSessionOwner):
            # Native Raven records always have a verified ERP owner.
            return (false(),)
        return (ModelRun.raven_owner_user_id == validate_access_user_id(owner.user_id),)

    @staticmethod
    def _native_job_owner_scope(owner: StudentAccessContext | DevSessionOwner | None):
        if owner is None:
            return ()
        if isinstance(owner, DevSessionOwner):
            return (false(),)
        return (RagChatJob.owner_user_id == validate_access_user_id(owner.user_id),)

    @staticmethod
    def _native_event_owner_scope(owner: StudentAccessContext | DevSessionOwner | None):
        if owner is None:
            return ()
        if isinstance(owner, DevSessionOwner):
            # Native Raven events are always tied to an ERP owner.
            return (false(),)
        return (ChatEvent.raven_owner_user_id == validate_access_user_id(owner.user_id),)

    def _event_rows(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ):
        """Return retained native events only; legacy projections were retired."""
        return select(
            literal("native").label("scope_kind"),
            ChatEvent.id.label("id"),
            ChatEvent.chat_id.label("chat_id"),
            ChatEvent.raven_owner_user_id.label("raven_owner_user_id"),
            ChatEvent.raven_site.label("raven_site"),
            ChatEvent.raven_channel_id.label("raven_channel_id"),
            ChatEvent.ui_session_id.label("ui_session_id"),
            ChatEvent.event_type.label("event_type"),
            ChatEvent.bucket_started_at.label("bucket_started_at"),
            ChatEvent.received_at.label("received_at"),
        ).where(
            ChatEvent.chat_id.is_(None),
            ChatEvent.received_at >= start_at,
            ChatEvent.received_at < end_at,
            *self._native_event_owner_scope(owner),
        ).subquery("analytics_events")

    def _aggregate_observed_focus(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ):
        """Aggregate only closed, bounded server-received focus intervals.

        The window is intentionally applied before ``LEAD``: an event just
        outside a requested report range cannot manufacture duration inside it.
        Consecutive focus events therefore make the earlier focus unmatched,
        rather than counting overlapping browser signals twice.
        """

        event_rows = self._event_rows(owner=owner, start_at=start_at, end_at=end_at)
        partition = (
            event_rows.c.scope_kind,
            event_rows.c.chat_id,
            event_rows.c.raven_owner_user_id,
            event_rows.c.raven_site,
            event_rows.c.raven_channel_id,
            event_rows.c.ui_session_id,
        )
        next_type = func.lead(event_rows.c.event_type).over(
            partition_by=partition,
            order_by=(event_rows.c.received_at.asc(), event_rows.c.id.asc()),
        )
        next_received_at = func.lead(event_rows.c.received_at).over(
            partition_by=partition,
            order_by=(event_rows.c.received_at.asc(), event_rows.c.id.asc()),
        )
        ordered = (
            select(
                event_rows.c.event_type.label("event_type"),
                event_rows.c.received_at.label("received_at"),
                next_type.label("next_event_type"),
                next_received_at.label("next_received_at"),
            )
            .select_from(event_rows)
            .subquery("ordered_focus_events")
        )
        duration_seconds = func.timestampdiff(
            literal_column("SECOND"), ordered.c.received_at, ordered.c.next_received_at
        )
        is_focus = ordered.c.event_type == "focus"
        valid_pair = and_(
            is_focus,
            ordered.c.next_event_type.in_(("blur", "close")),
            ordered.c.next_received_at > ordered.c.received_at,
            duration_seconds <= _MAX_OBSERVED_FOCUS_SECONDS,
        )
        unmatched_focus = and_(
            is_focus,
            or_(
                ordered.c.next_event_type.is_(None),
                ordered.c.next_received_at.is_(None),
                ordered.c.next_event_type.not_in(("blur", "close")),
                ordered.c.next_received_at <= ordered.c.received_at,
                duration_seconds > _MAX_OBSERVED_FOCUS_SECONDS,
            ),
        )
        return self._session.execute(
            select(
                func.coalesce(func.sum(case((valid_pair, duration_seconds), else_=0)), 0).label(
                    "observed_focus_seconds"
                ),
                func.coalesce(func.sum(case((valid_pair, 1), else_=0)), 0).label("focus_pair_count"),
                func.coalesce(func.sum(case((unmatched_focus, 1), else_=0)), 0).label(
                    "focus_unmatched_count"
                ),
            ).select_from(ordered)
        ).one()

    def aggregate_activity_peaks(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
        granularity: str,
        limit: int,
    ) -> tuple[ActivityBucket, ...]:
        """Return bounded Khartoum-local day/hour buckets using a verified fixed offset."""

        start, end = _analytics_window(start_at, end_at, limit)
        offset_seconds = _khartoum_offset_seconds(start, end)
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        local_time = func.timestampadd(literal_column("SECOND"), offset_seconds, event_rows.c.received_at)
        if granularity == "day":
            bucket = func.date_format(local_time, "%Y-%m-%dT00:00:00")
        elif granularity == "hour":
            bucket = func.date_format(local_time, "%Y-%m-%dT%H:00:00")
        else:
            raise ValueError("granularity must be day or hour")
        session_buckets = (
            select(
                bucket.label("bucket_started_at"),
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
                func.count().label("event_count"),
            )
            .group_by(
                bucket,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
            )
            .subquery("analytics_peak_sessions")
        )
        rows = self._session.execute(
            select(
                session_buckets.c.bucket_started_at,
                func.sum(session_buckets.c.event_count).label("event_count"),
                func.count().label("active_sessions"),
            )
            .select_from(session_buckets)
            .group_by(session_buckets.c.bucket_started_at)
            .order_by(func.sum(session_buckets.c.event_count).desc(), session_buckets.c.bucket_started_at.desc())
            .limit(limit)
        ).all()
        return tuple(ActivityBucket(*row) for row in rows)

    def aggregate_owned_activity_buckets(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        start_at: datetime,
        end_at: datetime,
        limit: int,
    ) -> tuple[ActivityBucket, ...]:
        """Return bounded UTC buckets; presentation converts them to Africa/Khartoum."""

        start, end = _analytics_window(start_at, end_at, limit)
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        session_buckets = (
            select(
                event_rows.c.bucket_started_at,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
                func.count().label("event_count"),
            )
            .group_by(
                event_rows.c.bucket_started_at,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
            )
            .subquery("analytics_owned_bucket_sessions")
        )
        rows = self._session.execute(
            select(
                session_buckets.c.bucket_started_at,
                func.sum(session_buckets.c.event_count).label("event_count"),
                func.count().label("active_sessions"),
            )
            .select_from(session_buckets)
            .group_by(session_buckets.c.bucket_started_at)
            .order_by(session_buckets.c.bucket_started_at.desc())
            .limit(limit)
        ).all()
        return tuple(ActivityBucket(*row) for row in rows)

    def list_training_examples(
        self,
        *,
        review_state: str | None,
        dataset_version: str | None,
        before: TrainingExampleCursor | None,
        limit: int,
        eligible_only: bool = False,
    ) -> tuple[TrainingExample, ...]:
        """Bounded keyset listing for a route that has already authorized review access."""

        _validate_limit(limit, maximum=100)
        conditions = []
        if review_state is not None:
            conditions.append(TrainingExample.review_state == validate_analytics_choice(review_state, "review_state", VALID_MODEL_RUN_REVIEW_STATES))
        if dataset_version is not None:
            conditions.append(TrainingExample.dataset_version == validate_analytics_identifier(dataset_version, "dataset_version", nullable=False))
        if before is not None:
            validate_uuid(before.example_id, "before.example_id")
            timestamp = _database_utc(before.created_at)
            conditions.append(or_(TrainingExample.created_at < timestamp, and_(TrainingExample.created_at == timestamp, TrainingExample.id < before.example_id)))
        if eligible_only:
            conditions.append(TrainingExample.eligible.is_(True))
        return tuple(self._session.scalars(
            select(TrainingExample).where(*conditions).order_by(TrainingExample.created_at.desc(), TrainingExample.id.desc()).limit(limit)
        ))

    def export_approved_training_examples(
        self, *, dataset_version: str, before: TrainingExampleCursor | None, limit: int
    ) -> tuple[TrainingExample, ...]:
        """Return only explicitly approved, eligible records for a bounded trusted export."""

        _validate_limit(limit, maximum=100)
        return self.list_training_examples(
            review_state="approved", dataset_version=dataset_version, before=before, limit=limit, eligible_only=True
        )

    @staticmethod
    def _assert_native_owner(owner: StudentAccessContext | DevSessionOwner, native: RavenMessageRef) -> None:
        if isinstance(owner, DevSessionOwner) or validate_access_user_id(owner.user_id) != native.owner_user_id:
            raise AnalyticsNotFound("native Raven source is not accessible")

    @staticmethod
    def _assert_native_run_owner(owner: StudentAccessContext | DevSessionOwner, run: ModelRun) -> None:
        if isinstance(owner, DevSessionOwner) or run.raven_owner_user_id != validate_access_user_id(owner.user_id):
            raise AnalyticsNotFound("native model run is not accessible")

    def _owned_chat(
        self, owner: StudentAccessContext | DevSessionOwner, chat_id: UUID, *, lock: bool = False
    ) -> Chat:
        chat = self._chat(chat_id, lock=lock)
        if isinstance(owner, DevSessionOwner):
            if chat.dev_session_id != validate_dev_session_digest(owner.digest):
                raise ChatNotFound("chat is not accessible to this development session")
        elif chat.user_id != validate_access_user_id(owner.user_id):
            raise ChatNotFound("chat is not accessible to this user")
        return chat

    @staticmethod
    def _owner_filter(owner: StudentAccessContext | DevSessionOwner):
        if isinstance(owner, DevSessionOwner):
            return Chat.dev_session_id == validate_dev_session_digest(owner.digest)
        return Chat.user_id == validate_access_user_id(owner.user_id)

    def _chat(self, chat_id: UUID, *, lock: bool = False) -> Chat:
        validate_uuid(chat_id, "chat_id")
        statement = select(Chat).where(Chat.id == chat_id)
        if lock:
            statement = statement.with_for_update()
        chat = self._session.scalar(statement)
        if chat is None:
            raise ChatNotFound("chat is not accessible")
        return chat

    def _assert_message(self, message_id: UUID | None, chat_id: UUID, roles: tuple[str, ...]) -> None:
        if message_id is not None:
            validate_uuid(message_id, "message_id")
            message = self._session.scalar(
                select(Message).where(
                    Message.id == message_id,
                    Message.chat_id == chat_id,
                    Message.role.in_(roles),
                )
            )
            if message is None:
                raise AnalyticsNotFound("message is not available in this chat")

    def _message(self, message_id: UUID, chat_id: UUID, role: str, *, lock: bool = False) -> Message:
        validate_uuid(message_id, "message_id")
        statement = select(Message).where(Message.id == message_id, Message.chat_id == chat_id, Message.role == role)
        if lock:
            statement = statement.with_for_update()
        message = self._session.scalar(statement)
        if message is None:
            raise AnalyticsNotFound("message is not available in this chat")
        return message

    def _assert_training_run(
        self, run_id: UUID | None, chat_id: UUID, question_message_id: UUID, answer_message_id: UUID
    ) -> None:
        if run_id is None:
            return
        run = self._session.get(ModelRun, run_id)
        if (
            run is None
            or run.chat_id != chat_id
            or run.triggering_message_id != question_message_id
            or run.answer_message_id != answer_message_id
        ):
            raise AnalyticsNotFound("model run does not match the training source")

    def _assert_training_feedback(self, feedback_id: UUID | None, chat_id: UUID, answer_message_id: UUID) -> MessageFeedback | None:
        if feedback_id is None:
            return None
        feedback = self._session.get(MessageFeedback, feedback_id)
        if feedback is None or feedback.chat_id != chat_id or feedback.message_id != answer_message_id:
            raise AnalyticsNotFound("feedback does not match the training source")
        return feedback

    @staticmethod
    def _assert_same_start(run: ModelRun, payload: ModelRunStart) -> None:
        prompt_messages = (
            [message.model_dump(mode="json") for message in payload.prompt_messages]
            if payload.prompt_messages is not None
            else None
        )
        request_parameters = (
            payload.request_parameters.model_dump(mode="json") if payload.request_parameters is not None else None
        )
        input_attachment = (
            payload.input_attachment.model_dump(mode="json") if payload.input_attachment is not None else None
        )
        native = payload.native_ref
        if (run.chat_id, run.raven_owner_user_id, run.raven_site, run.raven_channel_id,
            run.raven_triggering_message_id, run.triggering_message_id, run.invocation_kind, run.provider,
            run.configured_model, run.logical_request_id, run.prompt_version, run.prompt_messages,
            run.request_parameters, run.input_attachment) != (
            payload.chat_id, native.owner_user_id if native else None, native.site if native else None,
            native.channel_id if native else None, native.message_id if native else None,
            payload.triggering_message_id, payload.invocation_kind, payload.provider, payload.configured_model,
            payload.logical_request_id, payload.prompt_version, prompt_messages, request_parameters, input_attachment,
        ):
            raise AnalyticsConflict("model run ID is already bound to different data")

    @staticmethod
    def _assert_same_finish(run: ModelRun, payload: ModelRunFinish) -> None:
        fields = ("outcome", "gateway_request_id", "upstream_http_status", "failure_kind", "returned_model",
                  "latency_ms", "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
                  "usage_source", "finish_reason")
        if any(getattr(run, field) != getattr(payload, field) for field in fields):
            raise AnalyticsConflict("model run is already finished with different data")

    @staticmethod
    def _assert_same_retrieval(
        row: RetrievalResult, chat_id: UUID, retrieval_request_id: UUID, model_run_id: UUID | None, payload: RetrievalResultCreate
    ) -> None:
        if (row.chat_id, row.retrieval_request_id, row.model_run_id, row.query_message_id, row.provider, row.collection_name,
            row.document_id, row.chunk_id, row.selected_rank, row.vector_score, row.reranker_score) != (
            chat_id, retrieval_request_id, model_run_id, payload.query_message_id, payload.provider, payload.collection_name,
            payload.document_id, payload.chunk_id, payload.selected_rank, payload.vector_score, payload.reranker_score,
        ):
            raise AnalyticsConflict("retrieval result ID is already bound to different data")

    @staticmethod
    def _assert_same_training_draft(
        example: TrainingExample, payload: TrainingExampleDraftCreate, prompt: str, completion: str
    ) -> None:
        if (example.chat_id, example.question_message_id, example.model_run_id, example.source_feedback_id,
            example.dataset_version, example.prompt_snapshot, example.completion_snapshot) != (
            payload.chat_id, payload.question_message_id, payload.model_run_id, payload.source_feedback_id,
            payload.dataset_version, prompt, completion,
        ):
            raise AnalyticsConflict("training example already has a different immutable source")


def _optional_int(value: object | None) -> int | None:
    return None if value is None else int(value)


def _sum_optional(first: int | None, second: int | None) -> int | None:
    if first is None and second is None:
        return None
    return (first or 0) + (second or 0)


def _weighted_average(
    first: float | None, first_count: int | None, second: float | None, second_count: int | None
) -> float | None:
    left, right = first_count or 0, second_count or 0
    if not left and not right:
        return None
    return (((first or 0) * left) + ((second or 0) * right)) / (left + right)


def _event_bucket(value: datetime) -> datetime:
    normalized = _database_utc(value)
    return normalized.replace(second=normalized.second - normalized.second % 15, microsecond=0)


def _database_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _is_empty_feedback(payload: MessageFeedbackUpsert) -> bool:
    return not any((payload.feedback, payload.reason_code, payload.detail, payload.suggested_answer))


def _analytics_window(start_at: datetime, end_at: datetime, limit: int) -> tuple[datetime, datetime]:
    _validate_limit(limit, maximum=365)
    start, end = _database_utc(start_at), _database_utc(end_at)
    if end <= start:
        raise ValueError("end_at must be after start_at")
    if end - start > timedelta(days=366):
        raise ValueError("analytics window must not exceed 366 days")
    return start, end


def _validate_limit(value: int, *, maximum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")


def _khartoum_offset_seconds(start_at: datetime, end_at: datetime) -> int:
    zone = ZoneInfo("Africa/Khartoum")
    start_offset = start_at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    end_offset = end_at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    if start_offset is None or end_offset is None or start_offset != end_offset:
        raise ValueError("analytics window crosses a Khartoum offset transition")
    return int(start_offset.total_seconds())
