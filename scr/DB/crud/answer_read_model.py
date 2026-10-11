"""The read model the ``answering`` slice publishes over its own tables.

``rag_chat_jobs`` and ``model_runs`` belong to ``answering``.  Until
2026-10-11 the analytics repositories joined both tables directly, which made
``analytics`` and ``answering`` import each other.  The user's decision ق-ل
replaced that with this published read model: ``analytics`` queries it and
never names ``RagChatJob`` or ``ModelRun``, and ``answering`` imports nothing
from ``analytics``.

Two kinds of reader use it:

* **Report projections** (``accepted_answer_questions``, ``native_model_runs``)
  are SQL subqueries with fixed, labelled columns.  A report composes them in
  one statement, so the aggregate is still computed by the database exactly as
  before; only the definition of "an accepted native question" and "a native
  model run" now lives with the table's owner.
* **Delivered-answer checks** (``AnswerReadModel``) verify, under a row lock in
  the caller's transaction, that a Raven reply is the durable delivered answer
  of one native job.  ``analytics`` (training drafts) calls it directly.
  ``conversation`` (feedback) declares its own port,
  ``conversation_activity.DeliveredAnswerVerifier``, which this class satisfies
  structurally; the composition root passes it in, so ``conversation`` never
  imports ``answering`` (``answering`` already imports ``conversation``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.sql import Subquery

from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.schemas.raven_provenance import RavenMessageRef

__all__ = [
    "AnswerReadModel",
    "DeliveredAnswer",
    "DeliveredAnswerNotFound",
    "accepted_answer_questions",
    "native_model_runs",
]


class DeliveredAnswerNotFound(PermissionError):
    """A Raven reply is not the verified, durable delivered answer of a native job."""


@dataclass(frozen=True, slots=True)
class DeliveredAnswer:
    """The question a delivered native answer was generated for."""

    question_message_id: str
    question_digest: str | None
    question: str | None


class AnswerReadModel:
    """Session-bound delivered-answer checks.  Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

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
        )

    def is_succeeded_answer_run(
        self, *, model_run_id: UUID, question: RavenMessageRef, answer: RavenMessageRef
    ) -> bool:
        """Whether ``model_run_id`` is the succeeded native run of exactly this pair."""
        run = self._session.get(ModelRun, model_run_id)
        return not (
            run is None or run.chat_id is not None or run.outcome != "succeeded"
            or (run.raven_owner_user_id, run.raven_site, run.raven_channel_id,
                run.raven_triggering_message_id, run.raven_answer_message_id)
            != (question.owner_user_id, question.site, question.channel_id,
                question.message_id, answer.message_id)
        )


def accepted_answer_questions(*, start_at: datetime, end_at: datetime, name: str) -> Subquery:
    """One row per native answer job accepted in ``[start_at, end_at)``.

    Columns: ``owner_user_id``, ``site``, ``channel_id``.  Title and summary
    jobs are not questions, and a projection-era (``chat_id``) job is never
    counted.  ``name`` is the SQL alias, so one statement can use several.
    """
    return (
        select(
            RagChatJob.owner_user_id.label("owner_user_id"),
            RagChatJob.site.label("site"),
            RagChatJob.channel_id.label("channel_id"),
        )
        .where(
            RagChatJob.kind == "answer",
            RagChatJob.chat_id.is_(None),
            RagChatJob.accepted_at >= start_at,
            RagChatJob.accepted_at < end_at,
        )
        .subquery(name)
    )


def native_model_runs(*, start_at: datetime, end_at: datetime, name: str) -> Subquery:
    """One row per native model run started in ``[start_at, end_at)``.

    Columns: ``owner_user_id``, ``site``, ``channel_id``, ``outcome``,
    ``usage_source``, ``input_tokens``, ``output_tokens``, ``total_tokens``,
    ``latency_ms``.  No prompt, answer or provider request value is exposed.
    """
    return (
        select(
            ModelRun.raven_owner_user_id.label("owner_user_id"),
            ModelRun.raven_site.label("site"),
            ModelRun.raven_channel_id.label("channel_id"),
            ModelRun.outcome.label("outcome"),
            ModelRun.usage_source.label("usage_source"),
            ModelRun.input_tokens.label("input_tokens"),
            ModelRun.output_tokens.label("output_tokens"),
            ModelRun.total_tokens.label("total_tokens"),
            ModelRun.latency_ms.label("latency_ms"),
        )
        .where(
            ModelRun.chat_id.is_(None),
            ModelRun.started_at >= start_at,
            ModelRun.started_at < end_at,
        )
        .subquery(name)
    )
