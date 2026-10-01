"""Real server-bucketed native event writer against disposable MariaDB."""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.native_analytics import NativeAnalyticsRepository
from scr.DB.schemas.native_analytics import NativeChatEventCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef


@pytest.mark.non_rag_mariadb
def test_native_event_writer_commits_owner_scoped_bucketed_row(migrated_native_schema) -> None:
    reference = RavenConversationRef(owner_user_id="synthetic.student@example.invalid", site="synthetic.test", channel_id=f"thread-{uuid4().hex}")
    event_id = uuid4()
    with Session(migrated_native_schema) as session:
        result, recorded_id = NativeAnalyticsRepository(session).record_event(reference=reference, payload=NativeChatEventCreate(event_id=event_id, ui_session_id=uuid4(), event_type="focus"))
        session.commit()
    with Session(migrated_native_schema) as session:
        from scr.DB.models.chat_event import ChatEvent
        stored = session.get(ChatEvent, event_id)
        assert (result, recorded_id) == ("recorded", event_id)
        assert stored is not None and stored.chat_id is None and stored.raven_owner_user_id == reference.owner_user_id

@pytest.mark.non_rag_mariadb
def test_native_event_replay_is_deduplicated_without_creating_a_second_row(migrated_native_schema) -> None:
    from sqlalchemy import func, select

    from scr.DB.models.chat_event import ChatEvent

    reference = RavenConversationRef(
        owner_user_id="synthetic.student@example.invalid",
        site="synthetic.test",
        channel_id=f"thread-{uuid4().hex}",
    )
    payload = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open")
    with Session(migrated_native_schema) as session:
        result, event_id = NativeAnalyticsRepository(session).record_event(reference=reference, payload=payload)
        session.commit()
    with Session(migrated_native_schema) as session:
        replay_result, replay_id = NativeAnalyticsRepository(session).record_event(reference=reference, payload=payload)
        session.commit()
    with Session(migrated_native_schema) as session:
        count = session.scalar(select(func.count()).select_from(ChatEvent).where(ChatEvent.id == payload.event_id))
    assert (result, event_id, replay_result, replay_id, count) == ("recorded", payload.event_id, "deduplicated", payload.event_id, 1)


def _verified_source(*, owner: str, channel: str, message_id: str, content: str, role: str):
    """Synthetic resolver output; the tested repository never accepts browser fields."""
    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime.now(UTC)
    return VerifiedRavenSource(
        owner_user_id=owner,
        assigned_bot_id="synthetic-assistant-bot",
        site="synthetic.test",
        conversation_channel_id=channel,
        message_channel_id=channel,
        source_title=None,
        channel_created_at=now,
        channel_last_activity_at=now,
        last_activity_is_creation_fallback=False,
        message_id=message_id,
        content=content,
        message_created_at=now,
        role=role,  # type: ignore[arg-type]
        source_key=sha256(f"{channel}:{message_id}".encode()).hexdigest(),
        source_revision=1,
    )


def _seed_delivered_native_answer(session, *, owner: str, channel: str, question_id: str, answer_id: str, question: str, answer: str):
    """Seed only the delivered-answer prerequisite for feedback/training writers."""
    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.DB.models import RagChatJob

    job = RagChatJob(
        id=uuid4(),
        job_key=uuid4().hex * 2,
        kind="answer",
        owner_user_id=owner,
        site="synthetic.test",
        channel_id=channel,
        question_message_id=question_id,
        source_revision=1,
        question=question,
        question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=answer_id,
        answer_content=answer,
        answer_content_digest=sha256(answer.encode()).hexdigest(),
        state="delivered",
        completed_at=datetime.now(UTC),
    )
    session.add(job)
    session.flush()
    return job


@pytest.mark.non_rag_mariadb
def test_native_feedback_writer_commits_only_a_verified_delivered_assistant_reply(migrated_native_schema) -> None:
    from scr.DB.crud.native_analytics import NativeAnalyticsNotFound
    from scr.DB.schemas.native_analytics import NativeMessageFeedbackUpsert
    from scr.DB.models import MessageFeedback

    owner = "synthetic.student@example.invalid"
    channel = f"thread-{uuid4().hex}"
    question = _verified_source(owner=owner, channel=channel, message_id="question", content="synthetic question", role="user")
    answer = _verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    with Session(migrated_native_schema) as session:
        _seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=question.message_id,
            answer_id=answer.message_id, question=question.content, answer=answer.content,
        )
        stored = NativeAnalyticsRepository(session).set_feedback(
            source=answer,
            payload=NativeMessageFeedbackUpsert(
                feedback="like", reason_code="accurate", detail="synthetic detail", suggested_answer="synthetic correction"
            ),
        )
        assert stored is not None
        feedback_id = stored.id
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = session.get(MessageFeedback, feedback_id)
        assert stored is not None
        assert (
            stored.chat_id, stored.message_id, stored.raven_owner_user_id, stored.raven_site,
            stored.raven_channel_id, stored.raven_message_id, stored.feedback, stored.reason_code,
            stored.detail, stored.suggested_answer,
        ) == (None, None, owner, "synthetic.test", channel, "answer", "like", "accurate", "synthetic detail", "synthetic correction")
        wrong_owner = _verified_source(owner="synthetic.reviewer@example.invalid", channel=channel, message_id="answer", content="synthetic answer", role="assistant")
        with pytest.raises(NativeAnalyticsNotFound, match="not a verified delivered job"):
            NativeAnalyticsRepository(session).set_feedback(
                source=wrong_owner, payload=NativeMessageFeedbackUpsert(feedback="like")
            )
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_native_training_writer_and_review_commit_verified_pair_without_projection_ids(migrated_native_schema) -> None:
    from scr.DB.crud.analytics import AnalyticsConflict, AnalyticsRepository
    from scr.DB.schemas.analytics import ModelRunFinish, ModelRunStart, TrainingExampleEdit, TrainingExampleReview
    from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.DB.models import TrainingExample
    from scr.stores.access.backend_client import StudentAccessContext

    owner = "synthetic.student@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = _verified_source(owner=owner, channel=channel, message_id="question", content="synthetic question", role="user")
    answer = _verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    native_question = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=question.message_id)
    native_answer = RavenMessageRef(owner_user_id=owner, site="synthetic.test", channel_id=channel, message_id=answer.message_id)
    run_id = uuid4()

    # The delivered job is a prerequisite owned by the worker/receipt flow;
    # this test exercises native training creation and review against it.
    with Session(migrated_native_schema) as session:
        _seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=question.message_id,
            answer_id=answer.message_id, question=question.content, answer=answer.content,
        )
        AnalyticsRepository(session).start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id, native_ref=native_question, native_source_revision=1,
                invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            ),
        )
        AnalyticsRepository(session).finish_model_run(
            owner=access, run_id=run_id, native_ref=native_question, native_source_revision=1,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=1),
        )
        AnalyticsRepository(session).bind_native_model_run_answer(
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
    answer = _verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    wrong_question = _verified_source(owner=owner, channel=channel, message_id="question", content="different source content", role="user")
    with Session(migrated_native_schema) as session:
        _seed_delivered_native_answer(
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
