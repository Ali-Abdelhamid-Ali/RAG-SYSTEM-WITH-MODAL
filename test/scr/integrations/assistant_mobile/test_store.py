"""``MobileTurnStore``: turns, rate counting (R5), conversations (M1), paging and the job; citations are ``test_citations.py``."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource, RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.integrations.assistant_mobile.store import MobileTurnStore, TurnExists, TurnRecord
from scr.shared.mobile_channel import mobile_channel_id, mobile_general_channel_id, mobile_message_id

SITE = "college.test"
USER = "student@example.invalid"
COURSE = "eye-anatomy"
T0 = datetime(2026, 10, 29, 9, 0, 0, tzinfo=UTC)


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (MobileAssistantTurn, RagChatJob, RagLibraryNode, RagLibraryResource, RagLibraryVersion, RetrievalResult):
        model.__table__.create(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _record(owner: str = USER, *, minutes: int = 0, lesson: str | None = None) -> TurnRecord:
    request_id = uuid4()
    return TurnRecord(
        job_id=uuid4(), owner_user_id=owner, request_id=request_id, site=SITE,
        channel_id=mobile_channel_id(SITE, owner, COURSE), course=COURSE, lesson=lesson, mode="answer",
        question_digest="a" * 64, created_at=T0 + timedelta(minutes=minutes),
    )


def test_a_turn_is_found_only_by_its_owner_and_request_id(sessions) -> None:
    store = MobileTurnStore(sessions)
    record = _record(lesson="cornea")
    store.insert(record)
    assert store.find(owner_user_id=USER, request_id=record.request_id) == record
    assert store.find(owner_user_id="other@example.invalid", request_id=record.request_id) is None
    assert store.find(owner_user_id=USER, request_id=uuid4()) is None


def test_the_same_request_id_twice_is_turn_exists(sessions) -> None:
    store = MobileTurnStore(sessions)
    record = _record()
    store.insert(record)
    with pytest.raises(TurnExists):
        store.insert(replace(record, job_id=uuid4()))


def test_a_turn_without_a_job_can_be_released_and_one_with_a_job_cannot(sessions) -> None:
    store = MobileTurnStore(sessions)
    free, bound = _record(), _record(minutes=1)
    store.insert(free)
    store.insert(bound)
    with sessions() as session, session.begin():
        session.add(_job(bound))
    assert store.delete_unaccepted(free) is True
    assert store.delete_unaccepted(bound) is False
    assert store.find(owner_user_id=USER, request_id=free.request_id) is None
    assert store.find(owner_user_id=USER, request_id=bound.request_id) is not None


def test_recent_questions_are_counted_per_student_on_both_channels(sessions) -> None:
    """R5: the count is the student's answer jobs -- mobile and Raven -- never a course command."""

    store = MobileTurnStore(sessions)
    with sessions() as session, session.begin():
        for minutes in (0, 5, 9):
            record = _record(minutes=minutes)
            store.insert(record)
            session.add(_job(record, accepted=record.created_at))
        other = _record("other@example.invalid", minutes=9)
        session.add(_job(other, accepted=other.created_at))
        raven = replace(_record(minutes=7), channel_id="student@example.invalid _ assistant@example.invalid")
        session.add(_job(raven, accepted=raven.created_at))
        command = _record(minutes=8)
        session.add(_job(command, accepted=command.created_at, answer_reason="assistant_command"))
        image_turn = _record(minutes=8)
        session.add(_job(image_turn, accepted=image_turn.created_at, answer_reason="assistant_command_image"))
        title = _record(minutes=8)
        session.add(_job(title, accepted=title.created_at, kind="summary"))
    assert store.count_since(owner_user_id=USER, since=T0 + timedelta(minutes=5)) == 3
    assert store.count_since(owner_user_id=USER, since=T0) == 4
    assert store.count_since(owner_user_id=USER, since=T0 + timedelta(minutes=10)) == 0


def test_a_turn_keeps_its_conversation_id(sessions) -> None:
    store = MobileTurnStore(sessions)
    conversation = str(uuid4())
    record = replace(_record(), channel_id=mobile_channel_id(SITE, USER, COURSE, conversation),
                     conversation_id=conversation)
    store.insert(record)
    assert store.find(owner_user_id=USER, request_id=record.request_id).conversation_id == conversation


def test_conversations_are_grouped_by_channel_newest_activity_first(sessions) -> None:
    store = MobileTurnStore(sessions)
    conversation = str(uuid4())
    default_first, default_last = _record(minutes=0), _record(minutes=2)
    side_first = replace(_record(minutes=1), channel_id=mobile_channel_id(SITE, USER, COURSE, conversation),
                         conversation_id=conversation)
    side_last = replace(side_first, job_id=uuid4(), request_id=uuid4(), created_at=T0 + timedelta(minutes=5))
    other_course = replace(_record(minutes=9), course="eye-physiology",
                           channel_id=mobile_channel_id(SITE, USER, "eye-physiology"))
    other_student = _record("other@example.invalid", minutes=9)
    for record in (default_first, default_last, side_first, side_last, other_course, other_student):
        store.insert(record)
    with sessions() as session, session.begin():
        session.add(_job(side_first, question="Why is the cornea clear?"))
        session.add(_job(default_last, question="later"))  # the default's first turn has no job yet
    rows = store.conversations(owner_user_id=USER, course=COURSE)
    assert [(row.conversation_id, row.turn_count, row.first_question, row.last_activity_at) for row in rows] == [
        (conversation, 2, "Why is the cornea clear?", T0 + timedelta(minutes=5)),
        (None, 2, None, T0 + timedelta(minutes=2)),
    ]
    assert [row.channel_id for row in rows] == [side_first.channel_id, mobile_channel_id(SITE, USER, COURSE)]
    assert store.conversations(owner_user_id="nobody@example.invalid", course=COURSE) == []


def test_turns_page_newest_first_and_after_a_cursor(sessions) -> None:
    store = MobileTurnStore(sessions)
    records = [_record(minutes=minutes) for minutes in range(4)]
    for record in records:
        store.insert(record)
    first = store.page(owner_user_id=USER, limit=2)
    assert [item.request_id for item in first] == [records[3].request_id, records[2].request_id]
    rest = store.page(owner_user_id=USER, limit=10, before=first[-1])
    assert [item.request_id for item in rest] == [records[1].request_id, records[0].request_id]
    assert store.page(owner_user_id="other@example.invalid", limit=10) == []


def test_a_general_turn_is_stored_without_a_course_and_listed_apart(sessions) -> None:
    """2026-11-10: ``course=None`` is stored as ``''`` (NOT NULL column, no migration) and read back as ``None``."""

    store = MobileTurnStore(sessions)
    conversation = str(uuid4())
    in_course = _record(minutes=0)
    general = replace(_record(minutes=1), course=None, channel_id=mobile_general_channel_id(SITE, USER))
    general_side = replace(_record(minutes=2), course=None, conversation_id=conversation,
                           channel_id=mobile_general_channel_id(SITE, USER, conversation))
    for record in (in_course, general, general_side):
        store.insert(record)
    assert store.find(owner_user_id=USER, request_id=general.request_id) == general
    with sessions() as session:
        assert session.get(MobileAssistantTurn, general.job_id).course == ""
    assert [item.request_id for item in store.page(owner_user_id=USER, limit=10, general=True)] == [
        general_side.request_id, general.request_id]
    assert [item.request_id for item in store.page(owner_user_id=USER, limit=10, course=COURSE)] == [
        in_course.request_id]
    assert len(store.page(owner_user_id=USER, limit=10)) == 3
    with pytest.raises(ValueError):
        store.page(owner_user_id=USER, limit=10, course=COURSE, general=True)
    rows = store.conversations(owner_user_id=USER, course=None)
    assert [(row.conversation_id, row.channel_id) for row in rows] == [
        (conversation, general_side.channel_id), (None, general.channel_id)]
    assert [row.channel_id for row in store.conversations(owner_user_id=USER, course=COURSE)] == [
        in_course.channel_id]


def _job(
    record: TurnRecord, *, state: str = "delivered", decision: dict | None = None, accepted: datetime = T0,
    answer_reason: str | None = None, kind: str = "answer", question: str = "What is the cornea?",
) -> RagChatJob:
    return RagChatJob(
        id=record.job_id, job_key=uuid4().hex, kind=kind, owner_user_id=record.owner_user_id, site=SITE,
        channel_id=record.channel_id, question_message_id=mobile_message_id(record.request_id), source_revision=0,
        question=question, question_digest="a" * 64, state=state, answer_content="An answer. [S1]",
        answer_decision_json=json.dumps(decision) if decision is not None else None, failure_kind=None,
        accepted_at=accepted.replace(tzinfo=None), answer_reason=answer_reason,
    )


def test_the_job_reads_its_state_outcome_and_answer(sessions) -> None:
    store = MobileTurnStore(sessions)
    record = _record()
    assert store.job(record) is None
    with sessions() as session, session.begin():
        session.add(_job(record, decision={"outcome": "outside_sources"}))
    job = store.job(record)
    assert (job.state, job.outcome, job.answer_content) == ("delivered", "outside_sources", "An answer. [S1]")
    foreign = replace(record, owner_user_id="other@example.invalid")
    assert store.job(foreign) is None


def test_conversation_page_is_bounded_and_uses_keyset(sessions) -> None:
    store = MobileTurnStore(sessions)
    records = []
    for minute in range(3):
        conversation = str(uuid4())
        record = replace(_record(minutes=minute), conversation_id=conversation,
                         channel_id=mobile_channel_id(SITE, USER, COURSE, conversation))
        store.insert(record)
        records.append(record)
    first = store.conversation_page(owner_user_id=USER, course=COURSE, limit=2)
    assert [row.channel_id for row in first] == [records[2].channel_id, records[1].channel_id]
    second = store.conversation_page(owner_user_id=USER, course=COURSE, limit=2, before=first[-1])
    assert [row.channel_id for row in second] == [records[0].channel_id]
