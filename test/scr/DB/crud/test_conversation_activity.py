"""Native conversation activity writers (events, feedback) against disposable MariaDB.

``crud/conversation_activity.py`` (``conversation``) holds these writers since
2026-10-11 (ق-ل); the first three tests moved here from
``test_native_analytics.py``, the feedback one now passing ``answering``'s
verifier explicitly, as the composition root does.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.conversation_activity import (
    ConversationActivityConflict,
    ConversationActivityNotFound,
    ConversationActivityRateLimited,
    NativeConversationActivityRepository,
)
from scr.DB.schemas.conversation_activity import NativeChatEventCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef

from ._native_rows import seed_delivered_native_answer, verified_source


@pytest.mark.non_rag_mariadb
def test_native_event_writer_commits_owner_scoped_bucketed_row(migrated_native_schema) -> None:
    reference = RavenConversationRef(owner_user_id="synthetic.student@example.invalid", site="synthetic.test", channel_id=f"thread-{uuid4().hex}")
    event_id = uuid4()
    with Session(migrated_native_schema) as session:
        result, recorded_id = NativeConversationActivityRepository(session).record_event(reference=reference, payload=NativeChatEventCreate(event_id=event_id, ui_session_id=uuid4(), event_type="focus"))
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
        result, event_id = NativeConversationActivityRepository(session).record_event(reference=reference, payload=payload)
        session.commit()
    with Session(migrated_native_schema) as session:
        replay_result, replay_id = NativeConversationActivityRepository(session).record_event(reference=reference, payload=payload)
        session.commit()
    with Session(migrated_native_schema) as session:
        count = session.scalar(select(func.count()).select_from(ChatEvent).where(ChatEvent.id == payload.event_id))
    assert (result, event_id, replay_result, replay_id, count) == ("recorded", payload.event_id, "deduplicated", payload.event_id, 1)


@pytest.mark.non_rag_mariadb
def test_native_feedback_writer_commits_only_a_verified_delivered_assistant_reply(migrated_native_schema) -> None:
    from scr.DB.crud.answer_read_model import AnswerReadModel, DeliveredAnswerNotFound
    from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert
    from scr.DB.models import MessageFeedback

    owner = "synthetic.student@example.invalid"
    channel = f"thread-{uuid4().hex}"
    question = verified_source(owner=owner, channel=channel, message_id="question", content="synthetic question", role="user")
    answer = verified_source(owner=owner, channel=channel, message_id="answer", content="synthetic answer", role="assistant")
    with Session(migrated_native_schema) as session:
        seed_delivered_native_answer(
            session, owner=owner, channel=channel, question_id=question.message_id,
            answer_id=answer.message_id, question=question.content, answer=answer.content,
        )
        stored = NativeConversationActivityRepository(session).set_feedback(
            source=answer,
            payload=NativeMessageFeedbackUpsert(
                feedback="like", reason_code="accurate", detail="synthetic detail", suggested_answer="synthetic correction"
            ),
            delivered_answers=AnswerReadModel(session),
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
        wrong_owner = verified_source(owner="synthetic.reviewer@example.invalid", channel=channel, message_id="answer", content="synthetic answer", role="assistant")
        with pytest.raises(DeliveredAnswerNotFound, match="not a verified delivered job"):
            NativeConversationActivityRepository(session).set_feedback(
                source=wrong_owner, payload=NativeMessageFeedbackUpsert(feedback="like"),
                delivered_answers=AnswerReadModel(session),
            )
        session.rollback()


def test_conversation_activity_errors_keep_the_base_classes_the_routes_map() -> None:
    """The metadata routes map PermissionError to 404 and ValueError to 409/429/422."""

    assert issubclass(ConversationActivityNotFound, PermissionError)
    assert issubclass(ConversationActivityConflict, ValueError)
    assert issubclass(ConversationActivityRateLimited, ValueError)


def test_feedback_is_written_only_after_the_injected_verifier_proves_a_delivered_answer() -> None:
    """The port is consulted with the verified assistant reference, before any row is touched."""
    from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert

    owner = "synthetic.student@example.invalid"
    answer = verified_source(owner=owner, channel="thread-port", message_id="answer", content="shown text", role="assistant")
    seen = []

    class _Refusing:
        def require_delivered_answer(self, *, answer, content):
            seen.append((answer.owner_user_id, answer.site, answer.channel_id, answer.message_id, content))
            raise PermissionError("not delivered")

    class _NoSession:
        def __getattr__(self, name):
            raise AssertionError(f"the writer touched the session ({name}) before the verifier passed")

    with pytest.raises(PermissionError, match="not delivered"):
        NativeConversationActivityRepository(_NoSession()).set_feedback(
            source=answer, payload=NativeMessageFeedbackUpsert(feedback="like"), delivered_answers=_Refusing(),
        )
    assert seen == [(owner, "synthetic.test", "thread-port", "answer", "shown text")]

    question = verified_source(owner=owner, channel="thread-port", message_id="question", content="q", role="user")
    with pytest.raises(ConversationActivityNotFound, match="not a verified assistant source"):
        NativeConversationActivityRepository(_NoSession()).set_feedback(
            source=question, payload=NativeMessageFeedbackUpsert(feedback="like"), delivered_answers=_Refusing(),
        )
    assert len(seen) == 1
