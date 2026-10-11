"""Native Raven training-draft persistence with no Chat/Message projection fallback.

Since 2026-10-11 (the user's decision ق-ل) this module holds only the
``analytics`` slice's own writer, the curated training draft.  The other
writers it used to hold moved to their tables' owners:

* UI events and feedback -> ``conversation_activity.py`` (``conversation``);
* retrieval provenance and citations -> ``native_answer_evidence.py``
  (``answering``).

The delivered job and model run a draft is bound to are read through
``answer_read_model.py``, the read model ``answering`` publishes.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.DB.crud.answer_read_model import AnswerReadModel, DeliveredAnswerNotFound
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.training_example import TrainingExample
from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef
from scr.DB.validation import validate_access_user_id
from scr.integrations.raven_native_source import VerifiedRavenSource

from .raven_provenance import canonical_raven_provenance_key, validate_native_message


class NativeAnalyticsNotFound(PermissionError):
    """A verified native source has no eligible durable assistant record."""


class NativeAnalyticsConflict(ValueError):
    """A native idempotency or immutable provenance binding conflicts."""


class NativeAnalyticsRepository:
    """Write native-only training drafts under exact Raven provenance.

    Callers pass only resolver-proven ``VerifiedRavenSource`` references.
    This repository never accepts browser owner, site, channel, or transcript
    fields and never derives local Chat/Message UUIDs.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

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
        # The delivered job and its model run belong to ``answering``; read them
        # only through the read model that slice publishes.
        answers = AnswerReadModel(self._session)
        try:
            job = answers.require_delivered_answer(answer=answer_ref, content=answer.content)
        except DeliveredAnswerNotFound as error:
            raise NativeAnalyticsNotFound(str(error)) from error
        if job.question_message_id != question_ref.message_id or job.question_digest != question.question_digest or job.question != question.content:
            raise NativeAnalyticsConflict("native delivered job does not bind the exact question")
        if not answers.is_succeeded_answer_run(
            model_run_id=payload.model_run_id, question=question_ref, answer=answer_ref,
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
