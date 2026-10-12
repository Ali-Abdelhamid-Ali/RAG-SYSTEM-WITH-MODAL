"""Native conversation activity: UI events and feedback.

``crud/conversation_activity.py`` (``conversation``) holds these writers since
2026-10-11 (ق-ل).  Since M8.2 (2026-10-12) a UI event is not stored
(``chat_events`` was dropped): the event tests prove the conversation-state
row is still created, and the process-local ledger keeps the old replay and
rate rules.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.conversation_activity import (
    ConversationActivityConflict,
    ConversationActivityNotFound,
    ConversationActivityRateLimited,
    NATIVE_EVENT_BUCKET_CAPACITY,
    NATIVE_EVENT_BUCKET_SECONDS,
    NativeConversationActivityRepository,
    NativeConversationEventLedger,
)
from scr.DB.schemas.conversation_activity import NativeChatEventCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef

from ._native_rows import seed_delivered_native_answer, verified_source


def _reference(channel: str | None = None) -> RavenConversationRef:
    return RavenConversationRef(
        owner_user_id="synthetic.student@example.invalid",
        site="synthetic.test",
        channel_id=channel or f"thread-{uuid4().hex}",
    )


_BUCKET = datetime(2026, 3, 1, 10, 0, 0)


@pytest.mark.non_rag_mariadb
def test_native_event_creates_the_conversation_state_row_and_stores_no_event(migrated_native_schema) -> None:
    """M8.2: an event keeps its product effect (the typed state row) and leaves no event row."""
    from sqlalchemy import func, inspect, select

    from scr.DB.models import UserMemoryFact

    reference = _reference()
    ledger = NativeConversationEventLedger()
    event_id = uuid4()
    with Session(migrated_native_schema) as session:
        result = NativeConversationActivityRepository(session).record_event(
            reference=reference, payload=NativeChatEventCreate(event_id=event_id, ui_session_id=uuid4(), event_type="focus"),
            ledger=ledger,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        states = session.scalar(
            select(func.count()).select_from(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.user_id == reference.owner_user_id,
                UserMemoryFact.raven_site == reference.site,
                UserMemoryFact.raven_channel_id == reference.channel_id,
            )
        )
        tables = set(inspect(session.connection()).get_table_names())
    assert result == ("recorded", event_id)
    assert states == 1
    assert "chat_events" not in tables


@pytest.mark.non_rag_mariadb
def test_native_event_replay_is_deduplicated_and_reuses_the_one_state_row(migrated_native_schema) -> None:
    from sqlalchemy import func, select

    from scr.DB.models import UserMemoryFact

    reference = _reference()
    ledger = NativeConversationEventLedger()
    payload = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open")
    with Session(migrated_native_schema) as session:
        first = NativeConversationActivityRepository(session).record_event(reference=reference, payload=payload, ledger=ledger)
        session.commit()
    with Session(migrated_native_schema) as session:
        replay = NativeConversationActivityRepository(session).record_event(reference=reference, payload=payload, ledger=ledger)
        session.commit()
    with Session(migrated_native_schema) as session:
        states = session.scalar(
            select(func.count()).select_from(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_channel_id == reference.channel_id,
            )
        )
    assert (first, replay, states) == (("recorded", payload.event_id), ("deduplicated", payload.event_id), 1)


def test_the_event_ledger_keeps_the_dropped_unique_keys_rules() -> None:
    """Same id replay, same-allowance fresh id, id reuse with other data, and the 8-per-bucket cap."""

    ledger = NativeConversationEventLedger()
    reference = _reference("thread-ledger")
    sessions = [uuid4() for _ in range(9)]
    first = NativeChatEventCreate(event_id=uuid4(), ui_session_id=sessions[0], event_type="focus")
    assert ledger.admit(reference=reference, payload=first, bucket=_BUCKET) == ("recorded", first.event_id)
    assert ledger.admit(reference=reference, payload=first, bucket=_BUCKET) == ("deduplicated", first.event_id)
    with pytest.raises(ConversationActivityConflict, match="immutable data"):
        ledger.admit(
            reference=reference,
            payload=NativeChatEventCreate(event_id=first.event_id, ui_session_id=sessions[0], event_type="blur"),
            bucket=_BUCKET,
        )
    fresh = NativeChatEventCreate(event_id=uuid4(), ui_session_id=sessions[0], event_type="focus")
    assert ledger.admit(reference=reference, payload=fresh, bucket=_BUCKET) == ("deduplicated", first.event_id)
    for session_id in sessions[1:8]:
        payload = NativeChatEventCreate(event_id=uuid4(), ui_session_id=session_id, event_type="open")
        assert ledger.admit(reference=reference, payload=payload, bucket=_BUCKET) == ("recorded", payload.event_id)
    ninth = NativeChatEventCreate(event_id=uuid4(), ui_session_id=sessions[8], event_type="open")
    with pytest.raises(ConversationActivityRateLimited, match="bucket is full"):
        ledger.admit(reference=reference, payload=ninth, bucket=_BUCKET)
    # The next bucket and another conversation each have their own allowance.
    assert ledger.admit(reference=reference, payload=ninth, bucket=_BUCKET + timedelta(seconds=15))[0] == "recorded"
    other = NativeChatEventCreate(event_id=uuid4(), ui_session_id=sessions[8], event_type="open")
    assert ledger.admit(reference=_reference("thread-other"), payload=other, bucket=_BUCKET)[0] == "recorded"
    assert NATIVE_EVENT_BUCKET_CAPACITY == 8 and NATIVE_EVENT_BUCKET_SECONDS == 15


def test_the_event_ledger_forgets_an_uncommitted_admission_and_evicts_oldest_first() -> None:
    ledger = NativeConversationEventLedger(max_entries=2)
    reference = _reference("thread-evict")
    payloads = [NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open") for _ in range(3)]
    ledger.admit(reference=reference, payload=payloads[0], bucket=_BUCKET)
    ledger.forget(payloads[0].event_id)
    assert len(ledger) == 0
    assert ledger.admit(reference=reference, payload=payloads[0], bucket=_BUCKET)[0] == "recorded"
    for payload in payloads[1:]:
        ledger.admit(reference=reference, payload=payload, bucket=_BUCKET)
    assert len(ledger) == 2
    # The oldest entry was evicted, so its replay is admitted again: the
    # documented, bounded difference from the dropped unique index.
    assert ledger.admit(reference=reference, payload=payloads[0], bucket=_BUCKET)[0] == "recorded"
    with pytest.raises(ValueError):
        NativeConversationEventLedger(max_entries=0)


def test_the_replay_and_rate_guarantees_are_process_local() -> None:
    """M8.2 review, pinned on purpose: the 409/429 rules hold within one
    ledger only.  A restarted API process (or a second replica) starts with an
    empty ledger, so a replayed ``open`` is ``recorded`` again -- which is why
    wake-on-open keeps its own per-conversation cooldown -- and a full bucket
    in one process is not full in another."""

    reference = _reference("thread-restart")
    first_process, restarted = NativeConversationEventLedger(), NativeConversationEventLedger()
    opened = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open")
    assert first_process.admit(reference=reference, payload=opened, bucket=_BUCKET)[0] == "recorded"
    assert first_process.admit(reference=reference, payload=opened, bucket=_BUCKET)[0] == "deduplicated"
    assert restarted.admit(reference=reference, payload=opened, bucket=_BUCKET) == ("recorded", opened.event_id)
    conflicting = NativeChatEventCreate(event_id=opened.event_id, ui_session_id=uuid4(), event_type="blur")
    with pytest.raises(ConversationActivityConflict):
        first_process.admit(reference=reference, payload=conflicting, bucket=_BUCKET)
    assert NativeConversationEventLedger().admit(reference=reference, payload=conflicting, bucket=_BUCKET)[0] == "recorded"
    for _ in range(NATIVE_EVENT_BUCKET_CAPACITY - 1):
        first_process.admit(
            reference=reference,
            payload=NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open"),
            bucket=_BUCKET,
        )
    extra = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open")
    with pytest.raises(ConversationActivityRateLimited):
        first_process.admit(reference=reference, payload=extra, bucket=_BUCKET)
    assert restarted.admit(reference=reference, payload=extra, bucket=_BUCKET)[0] == "recorded"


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
