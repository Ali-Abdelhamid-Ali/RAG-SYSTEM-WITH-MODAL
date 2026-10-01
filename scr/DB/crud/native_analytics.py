"""Native Raven analytics persistence with no Chat/Message projection fallback."""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.DB.models.base import normalize_utc, utc_now
from scr.DB.models.chat_event import ChatEvent
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.training_example import TrainingExample
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.native_analytics import (
    NativeChatEventCreate,
    NativeMessageFeedbackUpsert,
    NativeTrainingDraftCreate,
)
from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef
from scr.DB.validation import validate_access_user_id
from scr.integrations.raven_native_source import (
    VerifiedRavenSource,
    deterministic_native_conversation_state_id,
)
from scr.stores.access.backend_client import StudentAccessContext

from .raven_provenance import (
    canonical_raven_provenance_key,
    validate_native_conversation,
    validate_native_message,
)


class NativeAnalyticsNotFound(PermissionError):
    """A verified native source has no eligible durable assistant record."""


class NativeAnalyticsConflict(ValueError):
    """A native idempotency or immutable provenance binding conflicts."""


class NativeAnalyticsRateLimited(ValueError):
    """The server-owned native conversation event allowance is exhausted."""


class NativeAnalyticsRepository:
    """Write native-only analytics records under exact Raven provenance.

    Callers pass only resolver-proven ``VerifiedRavenSource`` / conversation
    references.  This repository never accepts browser owner, site, channel,
    or transcript fields and never derives local Chat/Message UUIDs.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_event(
        self, *, reference: RavenConversationRef, payload: NativeChatEventCreate
    ) -> tuple[str, UUID]:
        """Store one server-bucketed native event without an ID-bypass path.

        The primary event ID makes an old browser replay idempotent forever.
        The provenance key instead represents the server-owned 15-second
        allowance, so fresh event IDs cannot inflate activity within one
        owner/site/channel/session/type bucket.
        """
        now = utc_now()
        bucket = now.replace(second=(now.second // 15) * 15, microsecond=0)
        self._lock_native_conversation_bucket(reference=reference, bucket=bucket)
        prior_by_id = self._session.get(ChatEvent, payload.event_id, with_for_update=True)
        if prior_by_id is not None:
            self._assert_same_event(prior_by_id, reference=reference, payload=payload)
            return "deduplicated", prior_by_id.id

        key = canonical_raven_provenance_key(
            record_type="native_event_bucket",
            values=(
                reference.owner_user_id,
                reference.site,
                reference.channel_id,
                str(payload.ui_session_id),
                payload.event_type,
                bucket.isoformat(),
            ),
        )
        winner = self._session.scalar(
            select(ChatEvent)
            .where(ChatEvent.raven_provenance_key == key)
            .with_for_update()
        )
        if winner is not None:
            self._assert_same_bucket(winner, reference=reference, payload=payload, bucket=bucket)
            return "deduplicated", winner.id

        self._assert_native_event_capacity(reference=reference, bucket=bucket)
        event = ChatEvent(
            id=payload.event_id,
            chat_id=None,
            raven_owner_user_id=reference.owner_user_id,
            raven_site=reference.site,
            raven_channel_id=reference.channel_id,
            raven_provenance_key=key,
            ui_session_id=payload.ui_session_id,
            event_type=payload.event_type,
            bucket_started_at=bucket,
            received_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(event)
                self._session.flush()
            return "recorded", event.id
        except IntegrityError:
            # A concurrent insert can win either the primary-ID replay race or
            # the native server-bucket key.  Reload the winner and prove it is
            # compatible instead of exposing an IntegrityError as HTTP 500.
            prior_by_id = self._session.get(ChatEvent, payload.event_id, with_for_update=True)
            if prior_by_id is not None:
                self._assert_same_event(prior_by_id, reference=reference, payload=payload)
                return "deduplicated", prior_by_id.id
            winner = self._session.scalar(
                select(ChatEvent)
                .where(ChatEvent.raven_provenance_key == key)
                .with_for_update()
            )
            if winner is None:
                raise
            self._assert_same_bucket(winner, reference=reference, payload=payload, bucket=bucket)
            return "deduplicated", winner.id

    def set_feedback(
        self, *, source: VerifiedRavenSource, payload: NativeMessageFeedbackUpsert
    ) -> MessageFeedback | None:
        """Set or clear one native assistant feedback row.

        A clear is idempotent.  Concurrent non-empty updates resolve to the
        later transaction after the unique native-answer key is reloaded; a
        conflicting provenance key is never silently repurposed.
        """
        reference = self._assistant_reference(source)
        self._delivered_native_job(source)
        key = canonical_raven_provenance_key(
            record_type="native_feedback",
            values=(reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, "feedback"),
        )
        validate_native_message(
            reference=reference, provenance_key=key, record_type="native_feedback", identity="feedback"
        )
        existing = self._session.scalar(
            select(MessageFeedback).where(MessageFeedback.raven_provenance_key == key).with_for_update()
        )
        if self._feedback_is_empty(payload):
            if existing is not None:
                self._assert_same_feedback(existing, reference=reference)
                self._session.delete(existing)
            return None
        if existing is None:
            candidate = MessageFeedback(
                chat_id=None,
                message_id=None,
                raven_owner_user_id=reference.owner_user_id,
                raven_site=reference.site,
                raven_channel_id=reference.channel_id,
                raven_message_id=reference.message_id,
                raven_provenance_key=key,
            )
            try:
                with self._session.begin_nested():
                    self._session.add(candidate)
                    self._session.flush()
                existing = candidate
            except IntegrityError:
                existing = self._session.scalar(
                    select(MessageFeedback)
                    .where(MessageFeedback.raven_provenance_key == key)
                    .with_for_update()
                )
                if existing is None:
                    raise
        self._assert_same_feedback(existing, reference=reference)
        existing.feedback = payload.feedback
        existing.reason_code = payload.reason_code
        existing.detail = payload.detail
        existing.suggested_answer = payload.suggested_answer
        return existing

    def create_training_draft(
        self,
        *,
        question: VerifiedRavenSource,
        answer: VerifiedRavenSource,
        payload: NativeTrainingDraftCreate,
    ) -> TrainingExample:
        question_ref = self._question_reference(question)
        answer_ref = self._assistant_reference(answer)
        if (
            question_ref.owner_user_id != answer_ref.owner_user_id
            or question_ref.site != answer_ref.site
            or question_ref.channel_id != answer_ref.channel_id
            or question_ref.message_id == answer_ref.message_id
        ):
            raise NativeAnalyticsConflict("native training pair is not one verified conversation")
        job = self._delivered_native_job(answer)
        if job.question_message_id != question_ref.message_id or job.question_digest != question.question_digest or job.question != question.content:
            raise NativeAnalyticsConflict("native delivered job does not bind the exact question")
        run = self._session.get(ModelRun, payload.model_run_id)
        if (
            run is None or run.chat_id is not None or run.outcome != "succeeded"
            or (run.raven_owner_user_id, run.raven_site, run.raven_channel_id,
                run.raven_triggering_message_id, run.raven_answer_message_id)
            != (question_ref.owner_user_id, question_ref.site, question_ref.channel_id,
                question_ref.message_id, answer_ref.message_id)
        ):
            raise NativeAnalyticsNotFound("native model run is not the delivered question/reply pair")
        feedback = self._training_feedback(answer_ref, payload.source_feedback_id)
        if payload.use_suggested_answer and (feedback is None or not feedback.suggested_answer):
            raise NativeAnalyticsConflict("native correction draft requires the selected feedback suggestion")
        completion = feedback.suggested_answer if payload.use_suggested_answer else answer.content
        key = canonical_raven_provenance_key(
            record_type="native_training",
            values=(answer_ref.owner_user_id, answer_ref.site, answer_ref.channel_id, answer_ref.message_id, "training"),
        )
        validate_native_message(
            reference=answer_ref, provenance_key=key, record_type="native_training", identity="training"
        )
        existing = self._session.scalar(
            select(TrainingExample).where(TrainingExample.raven_provenance_key == key).with_for_update()
        )
        if existing is not None:
            self._assert_same_training_example(
                existing,
                question=question_ref,
                answer=answer_ref,
                payload=payload,
                completion=completion,
                question_content=question.content,
            )
            return existing
        example = TrainingExample(
            chat_id=None,
            question_message_id=None,
            answer_message_id=None,
            raven_owner_user_id=question_ref.owner_user_id,
            raven_site=question_ref.site,
            raven_channel_id=question_ref.channel_id,
            raven_question_message_id=question_ref.message_id,
            raven_answer_message_id=answer_ref.message_id,
            raven_provenance_key=key,
            source_feedback_id=payload.source_feedback_id,
            model_run_id=payload.model_run_id,
            prompt_snapshot=question.content,
            completion_snapshot=completion,
            dataset_version=payload.dataset_version,
            eligible=False,
            review_state="pending",
        )
        try:
            with self._session.begin_nested():
                self._session.add(example)
                self._session.flush()
            return example
        except IntegrityError:
            winner = self._session.scalar(
                select(TrainingExample)
                .where(TrainingExample.raven_provenance_key == key)
                .with_for_update()
            )
            if winner is None:
                raise
            self._assert_same_training_example(
                winner,
                question=question_ref,
                answer=answer_ref,
                payload=payload,
                completion=completion,
                question_content=question.content,
            )
            return winner

    def _lock_native_conversation_bucket(
        self, *, reference: RavenConversationRef, bucket
    ) -> None:
        """Serialize the short native allowance on A's typed state row.

        A first UI open creates the same deterministic ``conversation_state``
        through A's validated repository port.  The subsequent row lock makes
        the count-and-insert check atomic without a process-local limiter or a
        new database table.
        """
        access = StudentAccessContext(
            user_id=reference.owner_user_id,
            role="student",
            course_offering_ids=(),
        )
        from scr.DB.crud.memory import ChatMemoryRepository

        state = ChatMemoryRepository(self._session).ensure_native_conversation_state_locked(
            access=access,
            state_id=deterministic_native_conversation_state_id(reference.site, reference.channel_id),
            site=reference.site,
            channel_id=reference.channel_id,
        )
        if state is None:
            raise NativeAnalyticsConflict("native conversation state is unavailable")

    def _assert_native_event_capacity(self, *, reference: RavenConversationRef, bucket) -> None:
        count = self._session.scalar(
            select(func.count())
            .select_from(ChatEvent)
            .where(
                ChatEvent.chat_id.is_(None),
                ChatEvent.raven_owner_user_id == reference.owner_user_id,
                ChatEvent.raven_site == reference.site,
                ChatEvent.raven_channel_id == reference.channel_id,
                ChatEvent.bucket_started_at == normalize_utc(bucket),
            )
        )
        if int(count or 0) >= 8:
            raise NativeAnalyticsRateLimited("native event bucket is full")

    @staticmethod
    def _assert_same_feedback(feedback: MessageFeedback, *, reference: RavenMessageRef) -> None:
        if (
            feedback.chat_id is not None
            or feedback.message_id is not None
            or (feedback.raven_owner_user_id, feedback.raven_site, feedback.raven_channel_id, feedback.raven_message_id)
            != (reference.owner_user_id, reference.site, reference.channel_id, reference.message_id)
        ):
            raise NativeAnalyticsConflict("native feedback provenance conflicts")

    @staticmethod
    def _assert_same_training_example(
        example: TrainingExample,
        *,
        question: RavenMessageRef,
        answer: RavenMessageRef,
        payload: NativeTrainingDraftCreate,
        completion: str,
        question_content: str,
    ) -> None:
        if (
            example.chat_id is not None
            or example.question_message_id is not None
            or example.answer_message_id is not None
            or (example.raven_owner_user_id, example.raven_site, example.raven_channel_id,
                example.raven_question_message_id, example.raven_answer_message_id,
                example.model_run_id, example.source_feedback_id, example.dataset_version,
                example.prompt_snapshot, example.completion_snapshot)
            != (question.owner_user_id, question.site, question.channel_id,
                question.message_id, answer.message_id, payload.model_run_id,
                payload.source_feedback_id, payload.dataset_version, question_content, completion)
        ):
            # The caller already proved source ACLs; this helper rechecks the
            # immutable stored identity *and snapshots* after a unique-key
            # race, so a concurrent request cannot change durable training
            # provenance or curated content.
            raise NativeAnalyticsConflict("native training draft conflicts with immutable provenance")

    @staticmethod
    def _feedback_is_empty(payload: NativeMessageFeedbackUpsert) -> bool:
        return all(value is None for value in (payload.feedback, payload.reason_code, payload.detail, payload.suggested_answer))

    @staticmethod
    def _conversation_reference(source: VerifiedRavenSource) -> RavenConversationRef:
        return RavenConversationRef(
            owner_user_id=validate_access_user_id(source.owner_user_id),
            site=source.site,
            channel_id=source.conversation_channel_id,
        )

    def _question_reference(self, source: VerifiedRavenSource) -> RavenMessageRef:
        if source.role != "user":
            raise NativeAnalyticsNotFound("native training question is not a verified user source")
        return RavenMessageRef(**self._conversation_reference(source).model_dump(), message_id=source.message_id)

    def _assistant_reference(self, source: VerifiedRavenSource) -> RavenMessageRef:
        if source.role != "assistant":
            raise NativeAnalyticsNotFound("native feedback source is not a verified assistant source")
        return RavenMessageRef(**self._conversation_reference(source).model_dump(), message_id=source.message_id)

    def _delivered_native_job(self, answer: VerifiedRavenSource) -> RagChatJob:
        reference = self._assistant_reference(answer)
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.owner_user_id == reference.owner_user_id,
                RagChatJob.site == reference.site,
                RagChatJob.channel_id == reference.channel_id,
                RagChatJob.raven_reply_message_id == reference.message_id,
                RagChatJob.state == "delivered",
            ).with_for_update()
        )
        if (
            job is None or job.answer_content is None or job.answer_content_digest is None
            or job.answer_content != answer.content
            or job.answer_content_digest != sha256(answer.content.encode("utf-8")).hexdigest()
        ):
            raise NativeAnalyticsNotFound("native assistant reply is not a verified delivered job")
        return job

    def _training_feedback(
        self, answer: RavenMessageRef, feedback_id: UUID | None
    ) -> MessageFeedback | None:
        if feedback_id is None:
            return None
        feedback = self._session.get(MessageFeedback, feedback_id)
        if (
            feedback is None or feedback.chat_id is not None or feedback.message_id is not None
            or (feedback.raven_owner_user_id, feedback.raven_site, feedback.raven_channel_id, feedback.raven_message_id)
            != (answer.owner_user_id, answer.site, answer.channel_id, answer.message_id)
        ):
            raise NativeAnalyticsNotFound("native feedback does not belong to the assistant reply")
        return feedback

    @staticmethod
    def _assert_same_event(event: ChatEvent, *, reference: RavenConversationRef, payload: NativeChatEventCreate) -> None:
        if (
            event.chat_id is not None
            or (event.raven_owner_user_id, event.raven_site, event.raven_channel_id,
                event.ui_session_id, event.event_type)
            != (reference.owner_user_id, reference.site, reference.channel_id,
                payload.ui_session_id, payload.event_type)
        ):
            raise NativeAnalyticsConflict("native event identifier conflicts with immutable data")

    @staticmethod
    def _assert_same_bucket(
        event: ChatEvent, *, reference: RavenConversationRef, payload: NativeChatEventCreate, bucket
    ) -> None:
        if (
            event.chat_id is not None
            or (event.raven_owner_user_id, event.raven_site, event.raven_channel_id,
                event.ui_session_id, event.event_type, normalize_utc(event.bucket_started_at))
            != (reference.owner_user_id, reference.site, reference.channel_id,
                payload.ui_session_id, payload.event_type, normalize_utc(bucket))
        ):
            raise NativeAnalyticsConflict("native event bucket conflicts with immutable data")
