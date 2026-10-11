"""Native training-draft writer against disposable MariaDB.

Since 2026-10-11 (ق-ل) ``crud/native_analytics.py`` holds only the training
draft; it reads the delivered job and model run through ``answering``'s read
model.  The event and feedback tests moved to ``test_conversation_activity.py``,
the retrieval and citation tests to ``test_native_answer_evidence.py``.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.native_analytics import NativeAnalyticsNotFound, NativeAnalyticsRepository

from ._native_rows import seed_delivered_native_answer, verified_source


@pytest.mark.non_rag_mariadb
def test_native_training_writer_and_review_commit_verified_pair_without_projection_ids(migrated_native_schema) -> None:
    from scr.DB.crud.analytics import AnalyticsConflict, AnalyticsRepository
    from scr.DB.crud.model_runs import ModelRunRepository
    from scr.DB.schemas.analytics import TrainingExampleEdit, TrainingExampleReview
    from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
    from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.DB.models import TrainingExample
    from scr.stores.access.backend_client import StudentAccessContext

    owner = "synthetic.student@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = verified_source(owner=owner, channel=channel, message_id="question", content="synthetic question", role="user")
    answer = verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    native_question = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id)
    native_answer = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=answer.message_id)
    run_id = uuid4()

    # The delivered job is a prerequisite owned by the worker/receipt flow;
    # this test exercises native training creation and review against it.
    with Session(migrated_native_schema) as session:
        seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=question.message_id,
            answer_id=answer.message_id, question=question.content, answer=answer.content,
        )
        ModelRunRepository(session).start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id, native_ref=native_question, native_source_revision=1,
                invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            ),
        )
        ModelRunRepository(session).finish_model_run(
            owner=access, run_id=run_id, native_ref=native_question, native_source_revision=1,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
        )
        ModelRunRepository(session).bind_native_model_run_answer(
            owner=access, run_id=run_id, native_answer=native_answer
        )
        draft = NativeAnalyticsRepository(session).create_training_draft(
            question=question,
            answer=answer,
            payload=NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=run_id),
        )
        draft_id = draft.id
        session.commit()

    with Session(migrated_native_schema) as session:
        reviewed = AnalyticsRepository(session).review_training_example(
            example_id=draft_id,
            reviewer_user_id="synthetic.reviewer@example.invalid",
            payload=TrainingExampleReview(review_state="approved", expected_review_version=0),
        )
        session.commit()
        assert reviewed.id == draft_id
    with Session(migrated_native_schema) as session:
        repository = AnalyticsRepository(session)
        with pytest.raises(AnalyticsConflict, match="out of date"):
            repository.review_training_example(
                example_id=draft_id,
                reviewer_user_id="synthetic.reviewer@example.invalid",
                payload=TrainingExampleReview(review_state="rejected", expected_review_version=0),
            )
        session.rollback()
        rejected = repository.review_training_example(
            example_id=draft_id,
            reviewer_user_id="synthetic.reviewer@example.invalid",
            payload=TrainingExampleReview(review_state="rejected", expected_review_version=1),
        )
        session.commit()
        assert (rejected.review_state, rejected.eligible, rejected.review_version) == ("rejected", False, 2)
    with Session(migrated_native_schema) as session:
        edited = AnalyticsRepository(session).edit_training_draft(
            example_id=draft_id,
            payload=TrainingExampleEdit(completion_snapshot="corrected synthetic answer", expected_review_version=2),
        )
        session.commit()
        assert edited.id == draft_id
    with Session(migrated_native_schema) as session:
        stored = session.get(TrainingExample, draft_id)
        assert stored is not None
        assert (
            stored.chat_id, stored.question_message_id, stored.answer_message_id,
            stored.raven_owner_user_id, stored.raven_site, stored.raven_channel_id,
            stored.raven_question_message_id, stored.raven_answer_message_id,
            stored.model_run_id, stored.prompt_snapshot, stored.completion_snapshot,
            stored.dataset_version, stored.review_state, stored.eligible,
            stored.reviewer_user_id, stored.reviewed_at, stored.review_version,
        ) == (
            None, None, None, owner, "synthetic.test", channel, "question", "answer",
            run_id, "synthetic question", "corrected synthetic answer", "synthetic-v1", "pending", False,
            None, None, 3,
        )


@pytest.mark.non_rag_mariadb
def test_native_training_rejects_a_question_that_does_not_match_the_delivered_pair_without_storage(
    migrated_native_schema,
) -> None:
    """A resolver-proven assistant cannot be paired with a different question snapshot."""

    from sqlalchemy import func, select

    from scr.DB.crud.native_analytics import NativeAnalyticsConflict
    from scr.DB.models import TrainingExample
    from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate

    owner = "synthetic.student@example.invalid"
    channel = f"thread-{uuid4().hex}"
    answer = verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    wrong_question = verified_source(owner=owner, channel=channel, message_id="question", content="different source content", role="user")
    with Session(migrated_native_schema) as session:
        seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=wrong_question.message_id,
            answer_id=answer.message_id, question="expected source content", answer=answer.content,
        )
        with pytest.raises(NativeAnalyticsConflict, match="exact question"):
            NativeAnalyticsRepository(session).create_training_draft(
                question=wrong_question,
                answer=answer,
                payload=NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4()),
            )
        session.rollback()
    with Session(migrated_native_schema) as session:
        assert session.scalar(select(func.count()).select_from(TrainingExample)) == 0


@pytest.mark.non_rag_mariadb
def test_native_training_refuses_an_undelivered_reply_and_an_unbound_run_as_not_found(migrated_native_schema) -> None:
    """Both read-model refusals stay the analytics not-found the route maps to 404."""
    from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate

    owner = "synthetic.student@example.invalid"
    channel = f"thread-{uuid4().hex}"
    question = verified_source(owner=owner, channel=channel, message_id="question", content="synthetic question", role="user")
    answer = verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    payload = NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4())
    with Session(migrated_native_schema) as session:
        with pytest.raises(NativeAnalyticsNotFound, match="not a verified delivered job"):
            NativeAnalyticsRepository(session).create_training_draft(question=question, answer=answer, payload=payload)
        seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=question.message_id,
            answer_id=answer.message_id, question=question.content, answer=answer.content,
        )
        with pytest.raises(NativeAnalyticsNotFound, match="not the delivered question/reply pair"):
            NativeAnalyticsRepository(session).create_training_draft(question=question, answer=answer, payload=payload)
        session.rollback()
