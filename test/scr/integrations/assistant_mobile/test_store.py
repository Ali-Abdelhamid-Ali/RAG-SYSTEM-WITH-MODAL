"""``MobileTurnStore``: turns, rate counting, paging, the job and its displayed citations (WS3)."""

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
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.DB.models.retrieval_result import RetrievalResult
from scr.integrations.assistant_mobile.store import MobileTurnStore, TurnExists, TurnRecord
from scr.shared.mobile_channel import mobile_channel_id, mobile_message_id
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias

SITE = "college.test"
USER = "student@example.invalid"
COURSE = "eye-anatomy"
T0 = datetime(2026, 10, 29, 9, 0, 0, tzinfo=UTC)


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (MobileAssistantTurn, RagChatJob, RagLibraryNode, RagLibraryResource, RetrievalResult):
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


def test_recent_turns_are_counted_per_student(sessions) -> None:
    store = MobileTurnStore(sessions)
    for minutes in (0, 5, 9):
        store.insert(_record(minutes=minutes))
    store.insert(_record("other@example.invalid", minutes=9))
    assert store.count_since(owner_user_id=USER, since=T0 + timedelta(minutes=5)) == 2
    assert store.count_since(owner_user_id=USER, since=T0) == 3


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


def _job(record: TurnRecord, *, state: str = "delivered", decision: dict | None = None) -> RagChatJob:
    return RagChatJob(
        id=record.job_id, job_key=uuid4().hex, kind="answer", owner_user_id=record.owner_user_id, site=SITE,
        channel_id=record.channel_id, question_message_id=mobile_message_id(record.request_id), source_revision=0,
        question="What is the cornea?", question_digest="a" * 64, state=state, answer_content="An answer. [S1]",
        answer_decision_json=json.dumps(decision) if decision is not None else None, failure_kind=None,
        accepted_at=T0.replace(tzinfo=None),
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


def test_citations_are_the_cited_published_rows_with_their_lms_names(sessions) -> None:
    store = MobileTurnStore(sessions)
    record = _record()
    course_ref = canonical_lms_course_ref(COURSE)
    lesson_alias = lms_node_alias("lesson", "cornea")
    with sessions() as session, session.begin():
        session.add(_job(record))
        session.add(RagLibraryNode(source_system="lms", source_id=COURSE, local_alias=lms_node_alias("course", COURSE),
                                   kind="course", title="Eye anatomy", course_ref=course_ref))
        session.add(RagLibraryNode(source_system="lms", source_id="cornea", local_alias=lesson_alias, kind="lesson",
                                   title="Cornea", course_ref=course_ref))
        resources = []
        for title, state, lesson in (("Cornea notes", "published", lesson_alias), ("Withdrawn", "withdrawn", None),
                                     ("Book", "published", None)):
            resource = RagLibraryResource(scope="public", course_ref=course_ref, title=title, publication_state=state,
                                          lesson_ref=lesson, created_by_user_id="m")
            session.add(resource)
            resources.append(resource)
        session.flush()
        for rank, (resource, cited) in enumerate(zip(resources + [resources[0]], (True, True, True, False)), start=1):
            session.add(RetrievalResult(
                id=uuid4(), raven_owner_user_id=USER, raven_site=SITE, raven_channel_id=record.channel_id,
                raven_query_message_id=mobile_message_id(record.request_id), raven_source_revision=0,
                raven_provenance_key=f"{rank:064d}", rag_library_resource_id=resource.id, retrieval_request_id=uuid4(),
                provider="qdrant", collection_name="c", chunk_id=f"chunk-{rank}", selected_rank=rank, cited=cited,
            ))
    job = store.job(record)
    rows = store.citations(job)
    assert [(row.rank, row.title, row.course, row.lesson) for row in rows] == [
        (1, "Cornea notes", COURSE, "cornea"),
        (3, "Book", COURSE, None),
    ]
