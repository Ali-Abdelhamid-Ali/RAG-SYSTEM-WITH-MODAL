"""The read model the ``answering`` slice publishes over ``rag_chat_jobs``.

``rag_chat_jobs`` belongs to ``answering``.  The user's decision ق-ل
(2026-10-11) published this read model so other slices never name
``RagChatJob`` directly.  Until M8.2 (2026-10-12) it also served two report
projections (``accepted_answer_questions``, ``native_model_runs``) and a
training-draft check over ``model_runs``; the owner's decision to keep only
product data in the database ("نشيل جداول التسجيل البحت بس") removed
``model_runs``, ``chat_events``, ``training_examples`` and the administrator
analytics/training routes that read them.  What is left is the one check a
live product write needs:

* **Delivered-answer check** (``AnswerReadModel``) verifies, under a row lock
  in the caller's transaction, that a Raven reply is the durable delivered
  answer of one native ``answer`` job: ``kind=answer``, ``state=delivered``,
  ``raven_reply_message_id`` equal to the reply, the same owner/site/channel,
  and stored answer text (and digest) equal to the reply text.
  ``conversation`` (feedback) declares its own port,
  ``conversation_activity.DeliveredAnswerVerifier``, which this class
  satisfies structurally; the composition root passes it in, so
  ``conversation`` never imports ``answering``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.schemas.raven_provenance import RavenMessageRef

__all__ = [
    "AnswerReadModel",
    "DeliveredAnswer",
    "DeliveredAnswerNotFound",
]


class DeliveredAnswerNotFound(PermissionError):
    """A Raven reply is not the verified, durable delivered answer of a native job."""


@dataclass(frozen=True, slots=True)
class DeliveredAnswer:
    """The question a delivered native answer was generated for."""

    question_message_id: str
    question_digest: str | None
    question: str | None
    job_id: UUID | None = None
    accepted_at: datetime | None = None
    traceparent: str | None = None


class AnswerReadModel:
    """Session-bound delivered-answer checks.  Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def student_feedback_trace_owner(self, job_id: UUID) -> str:
        """Metadata-only delivery port; never loads question or answer text."""
        owner = self._session.scalar(select(RagChatJob.owner_user_id).where(
            RagChatJob.id == job_id, RagChatJob.kind == "answer",
            RagChatJob.chat_id.is_(None), RagChatJob.state == "delivered",
        ))
        if not isinstance(owner, str) or not owner:
            raise DeliveredAnswerNotFound("feedback trace owner is unavailable")
        return owner

    def require_delivered_answer(self, *, answer: RavenMessageRef, content: str) -> DeliveredAnswer:
        """Lock and verify the delivered native job that produced ``answer``.

        ``answer`` must already be the caller's verified assistant reference;
        ``content`` is the reply text the native reader returned for it.  The
        job row is locked ``FOR UPDATE`` in the caller's transaction, and the
        stored answer and its digest must both match ``content``.
        """
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.owner_user_id == answer.owner_user_id,
                RagChatJob.site == answer.site,
                RagChatJob.channel_id == answer.channel_id,
                RagChatJob.raven_reply_message_id == answer.message_id,
                RagChatJob.state == "delivered",
            ).with_for_update()
        )
        if (
            job is None or job.answer_content is None or job.answer_content_digest is None
            or job.answer_content != content
            or job.answer_content_digest != sha256(content.encode("utf-8")).hexdigest()
        ):
            raise DeliveredAnswerNotFound("native assistant reply is not a verified delivered job")
        return DeliveredAnswer(
            question_message_id=job.question_message_id,
            question_digest=job.question_digest,
            question=job.question,
            job_id=job.id, accepted_at=job.accepted_at, traceparent=job.traceparent,
        )

    def advance_native_feedback_cursor(self, *, binding, revision, digest):
        job=self._session.scalar(select(RagChatJob).where(
            RagChatJob.id==binding.job_id,RagChatJob.kind=='answer',
            RagChatJob.chat_id.is_(None),RagChatJob.state=='delivered',
        ).with_for_update())
        if job is None:raise DeliveredAnswerNotFound('delivered feedback cursor unavailable')
        status,current=native_feedback_cursor_decision(job.native_feedback_source_revision,job.native_feedback_source_digest,revision,digest)
        if status=='applied':
            job.native_feedback_source_revision=revision;job.native_feedback_source_digest=digest
        return {'status':status,'current_revision':current}


class NativeFeedbackCursorConflict(ValueError):
    """Legacy/source revision conflict; never change delivered feedback ordering."""


def native_feedback_cursor_decision(stored_revision, stored_digest, revision, digest):
    if revision is None:
        if stored_revision is not None:raise NativeFeedbackCursorConflict('native_cursor_requires_revision')
        return 'legacy',None
    if type(revision)is not int or not 1<=revision<=2147483647 or not isinstance(digest,str)or len(digest)!=64 or any(c not in '0123456789abcdef'for c in digest):raise ValueError('invalid_native_feedback_cursor')
    if stored_revision is None:
        if stored_digest is not None:raise NativeFeedbackCursorConflict('stored_cursor_invalid')
        return 'applied',revision
    if type(stored_revision)is not int or not 1<=stored_revision<=2147483647 or not isinstance(stored_digest,str)or len(stored_digest)!=64 or any(c not in '0123456789abcdef'for c in stored_digest):raise NativeFeedbackCursorConflict('stored_cursor_invalid')
    if revision<stored_revision:return 'stale',stored_revision
    if revision==stored_revision:
        if digest!=stored_digest:raise NativeFeedbackCursorConflict('native_cursor_payload_conflict')
        return 'duplicate',stored_revision
    return 'applied',revision
