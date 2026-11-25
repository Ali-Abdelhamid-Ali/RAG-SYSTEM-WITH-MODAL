"""The course choice made by chat command, on the real MariaDB head (M13, T15).

Covers the conversation-state writer (``ChatMemoryRepository.get/set_course_selection``),
the epoch rules around the immutable material binding, and the job ledger's
assistant-turn path (``RagChatJobRepository``): acceptance that leaves the
binding alone, the atomic reply-plus-choice write, no follow-ups, and the
message ids later prompts exclude.
"""
from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import (
    ASSISTANT_TURN_ANSWER_REASON,
    ASSISTANT_TURN_IMAGE_REASON,
    JobConflict,
    JobLeaseLost,
    RagChatJobRepository,
)
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models import RagChatJob, UserMemoryFact
from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState
from scr.DB.schemas.native_library import NativeAnswerDecision, NativeLibrarySelection
from scr.integrations.raven_native_source import deterministic_native_conversation_state_id
from scr.stores.access.backend_client import StudentAccessContext

ACCESS = StudentAccessContext("synthetic.student@example.invalid", "student", ())
SITE = "synthetic-course-choice.test"
ANATOMY = "lms-course/" + "a" * 64
PHYSIOLOGY = "lms-course/" + "b" * 64
MENU = (CourseMenuEntry(ANATOMY, "علم التشريح"), CourseMenuEntry(PHYSIOLOGY, "Physiology"))


def _decision() -> NativeAnswerDecision:
    return NativeAnswerDecision(
        outcome="clarification", finish_reason=None, citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable",
        fallback_status="clarification", prompt_version="raven-native-answer-v1",
    )


def _accept(repository: RagChatJobRepository, *, channel: str, question: str, **extra) -> RagChatJob:
    job_id = uuid4()
    return repository.accept_native_answer_in_transaction(
        access=ACCESS, job_id=job_id, site=SITE, channel_id=channel,
        question_message_id=f"source-{job_id.hex}", source_revision=1, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=100, owner_queue_limit=100, **extra,
    )


def _state(session: Session, channel: str) -> UserMemoryFact:
    state = session.scalar(select(UserMemoryFact).where(
        UserMemoryFact.record_type == "conversation_state",
        UserMemoryFact.raven_site == SITE,
        UserMemoryFact.raven_channel_id == channel,
    ))
    assert state is not None
    return state


@pytest.mark.non_rag_mariadb
def test_the_choice_round_trips_on_the_conversation_state_row(migrated_native_schema) -> None:
    channel = f"thread-{uuid4().hex}"
    chosen = CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY,))
    with Session(migrated_native_schema) as session, session.begin():
        repository = ChatMemoryRepository(session)
        assert repository.get_course_selection(access=ACCESS, site=SITE, channel_id=channel) == CourseSelectionState()
        repository.set_course_selection(
            access=ACCESS, state_id=deterministic_native_conversation_state_id(SITE, channel), site=SITE,
            channel_id=channel, selection=chosen, clear_library_binding=False,
        )
    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        assert repository.get_course_selection(access=ACCESS, site=SITE, channel_id=channel) == chosen
        row = _state(session, channel)
        # One conversation-state row; no approval was fabricated.
        assert (row.record_type, row.approved_at, row.content) == ("conversation_state", None, None)
        assert row.rag_library_course_selection == chosen.canonical_json
        # Another student never reads this conversation's choice.
        other = StudentAccessContext("synthetic.other@example.invalid", "student", ())
        assert repository.get_course_selection(access=other, site=SITE, channel_id=channel) == CourseSelectionState()


@pytest.mark.non_rag_mariadb
def test_clearing_releases_the_binding_and_the_next_binding_opens_a_new_epoch(migrated_native_schema) -> None:
    channel = f"thread-{uuid4().hex}"
    anatomy = NativeLibrarySelection.from_values(course_ref=ANATOMY, chapter_refs=["chapter:one"])
    with Session(migrated_native_schema) as session, session.begin():
        jobs = RagChatJobRepository(session)
        first = _accept(jobs, channel=channel, question="first library question", library_selection=anatomy)
        assert first.rag_library_selection_version == 1
        row = _state(session, channel)
        row.summary, row.summary_version, row.summary_watermark_message_id = "Prior anatomy summary.", 3, "reply-1"
    with Session(migrated_native_schema) as session, session.begin():
        # Before the student clears, a question with no selection is refused.
        with pytest.raises(ValueError, match="requires a library selection"):
            _accept(RagChatJobRepository(session), channel=channel, question="plain question too early")
    with Session(migrated_native_schema) as session, session.begin():
        ChatMemoryRepository(session).set_course_selection(
            access=ACCESS, state_id=deterministic_native_conversation_state_id(SITE, channel), site=SITE,
            channel_id=channel, selection=CourseSelectionState(menu=MENU), clear_library_binding=True,
        )
    with Session(migrated_native_schema) as session, session.begin():
        row = _state(session, channel)
        assert (row.rag_library_course_ref, row.rag_library_selection_scope_digest) == (None, None)
        assert (row.summary, row.summary_version, row.summary_watermark_message_id) == (None, 4, None)
        assert row.rag_library_selection_version == 1  # kept: the next binding must not reuse it
        plain = _accept(RagChatJobRepository(session), channel=channel, question="plain chat after clearing")
        assert (plain.rag_library_selection_json, plain.rag_library_selection_version) == (None, None)
    with Session(migrated_native_schema) as session, session.begin():
        again = _accept(RagChatJobRepository(session), channel=channel, question="anatomy again",
                        library_selection=anatomy)
        # Same material as epoch 1, but a new epoch: epoch 1's turns stay out.
        assert again.rag_library_selection_version == 2
        assert _state(session, channel).rag_library_selection_version == 2


@pytest.mark.non_rag_mariadb
def test_an_assistant_turn_is_accepted_without_touching_the_binding(migrated_native_schema) -> None:
    channel = f"thread-{uuid4().hex}"
    anatomy = NativeLibrarySelection.from_values(course_ref=ANATOMY, chapter_refs=["chapter:one"])
    with Session(migrated_native_schema) as session, session.begin():
        jobs = RagChatJobRepository(session)
        _accept(jobs, channel=channel, question="bound question", library_selection=anatomy)
        command = _accept(jobs, channel=channel, question="/مواد", assistant_turn=True)
        assert (command.rag_library_selection_json, command.rag_library_selection_version) == (None, None)
        row = _state(session, channel)
        assert (row.rag_library_course_ref, row.rag_library_selection_version) == (ANATOMY, 1)
        with pytest.raises(ValueError, match="carries no library selection"):
            _accept(jobs, channel=channel, question="/مادة 1", assistant_turn=True, library_selection=anatomy)


@pytest.mark.non_rag_mariadb
def test_the_reply_and_the_choice_are_stored_together_and_get_no_follow_up(migrated_native_schema) -> None:
    channel = f"thread-{uuid4().hex}"
    chosen = CourseSelectionState(menu=MENU, selected=(ANATOMY,))
    reply_text = "تمام، هجاوبك من:\n• علم التشريح"
    with Session(migrated_native_schema) as session, session.begin():
        jobs = RagChatJobRepository(session)
        accepted = _accept(jobs, channel=channel, question="/مادة 1", assistant_turn=True)
        job_id, question_id = accepted.id, accepted.question_message_id
        claim = jobs.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None and claim.id == job_id
        with pytest.raises(ValueError, match="model-free"):
            jobs.persist_native_assistant_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=ACCESS, content=reply_text,
                answer_decision=NativeAnswerDecision(
                    outcome="model", finish_reason="stop", citation_status="not_applicable",
                    valid_citation_count=0, unknown_citation_count=0, source_count=0,
                    threshold_status="not_applicable", post_processing_status="not_applicable",
                    query_status="not_applicable", fallback_status="none", prompt_version="raven-native-answer-v1",
                ),
                course_selection=chosen,
            )
        jobs.persist_native_assistant_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=ACCESS, content=reply_text,
            answer_decision=_decision(), course_selection=chosen,
        )
        # The fence moved on: a retried worker cannot apply a second reply or choice.
        with pytest.raises(JobLeaseLost):
            jobs.persist_native_assistant_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=ACCESS, content="different reply",
                answer_decision=_decision(), course_selection=chosen,
            )
    with Session(migrated_native_schema) as session, session.begin():
        stored = session.get(RagChatJob, job_id)
        assert (stored.state, stored.answer_reason, stored.answer_content, stored.generation_started_at) == (
            "answered", ASSISTANT_TURN_ANSWER_REASON, reply_text, None,
        )
        assert ChatMemoryRepository(session).get_course_selection(access=ACCESS, site=SITE, channel_id=channel) == chosen
        jobs = RagChatJobRepository(session)
        delivery = jobs.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None and delivery.id == job_id
        jobs.record_native_delivery_receipt_and_enqueue_followups(
            job_id=job_id, lease_fence=delivery.lease_fence, access=ACCESS,
            actual_raven_reply_message_id="reply-command-1", summary_job_id=uuid4(),
        )
    with Session(migrated_native_schema) as session:
        kinds = set(session.scalars(select(RagChatJob.kind).where(RagChatJob.channel_id == channel)))
        assert kinds == {"answer"}, "a command reply must not enqueue a summary or a title"
        assert RagChatJobRepository(session).assistant_turn_message_ids(
            access=ACCESS, site=SITE, channel_id=channel,
        ) == frozenset({question_id, "reply-command-1"})


@pytest.mark.non_rag_mariadb
def test_acceptance_stores_its_assistant_turn_decision_on_the_job(migrated_native_schema) -> None:
    """Review fix: the dispatcher reads the decision; it never re-derives it.

    A marked job reaches the worker with its marker, is refused by both model
    persistence paths, and is excluded from later prompts even before its
    fixed reply exists.  An ordinary job carries no marker.
    """

    channel, other, third = (f"thread-{uuid4().hex}" for _ in range(3))
    with Session(migrated_native_schema) as session, session.begin():
        jobs = RagChatJobRepository(session)
        # One job per conversation: claims are serialized per conversation.
        plain = _accept(jobs, channel=other, question="ordinary question")
        assert plain.answer_reason is None
        question = _accept(jobs, channel=third, question="question whose courses could not be scoped",
                           assistant_turn=True)
        assert question.answer_reason == ASSISTANT_TURN_ANSWER_REASON
        image = _accept(jobs, channel=channel, question="what is in this picture?", assistant_turn=True,
                        image_needs_course=True)
        assert image.answer_reason == ASSISTANT_TURN_IMAGE_REASON
        with pytest.raises(ValueError, match="requires an assistant turn"):
            _accept(jobs, channel=channel, question="image only", image_needs_course=True)
        # Excluded from later prompts even before the fixed reply exists.
        assert jobs.assistant_turn_message_ids(access=ACCESS, site=SITE, channel_id=channel) == frozenset(
            {image.question_message_id}
        )
        assert jobs.assistant_turn_message_ids(access=ACCESS, site=SITE, channel_id=other) == frozenset()
        claims = {}
        for _ in range(3):
            claim = jobs.claim_next_generation(lease_seconds=30, native_only=True)
            assert claim is not None
            claims[claim.id] = claim
        assert claims[plain.id].answer_reason is None
        assert claims[question.id].answer_reason == ASSISTANT_TURN_ANSWER_REASON
        assert claims[image.id].answer_reason == ASSISTANT_TURN_IMAGE_REASON
        no_context = NativeAnswerDecision(
            outcome="clarification", finish_reason=None, citation_status="not_applicable",
            valid_citation_count=0, unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
            post_processing_status="not_applicable", query_status="not_applicable",
            fallback_status="clarification", prompt_version="raven-native-answer-v1",
        )
        with pytest.raises(JobConflict, match="never answered by the model"):
            jobs.persist_native_no_context_answer_if_fenced(
                job_id=image.id, lease_fence=claims[image.id].lease_fence, access=ACCESS,
                content="an answer", answer_decision=no_context,
            )
        jobs.persist_native_assistant_answer_if_fenced(
            job_id=image.id, lease_fence=claims[image.id].lease_fence, access=ACCESS,
            content="choose a course first", answer_decision=_decision(), course_selection=None,
        )
        assert image.answer_reason == ASSISTANT_TURN_ANSWER_REASON and image.state == "answered"


@pytest.mark.non_rag_mariadb
def test_selection_change_invalidates_old_empty_summary_snapshot(migrated_native_schema):
    channel = f'thread-{uuid4().hex}'
    anatomy = NativeLibrarySelection.from_values(course_ref=ANATOMY, chapter_refs=['chapter:one'])
    physiology = NativeLibrarySelection.from_values(course_ref=PHYSIOLOGY, chapter_refs=['chapter:two'])
    with Session(migrated_native_schema) as session, session.begin():
        jobs = RagChatJobRepository(session)
        _accept(jobs, channel=channel, question='first', library_selection=anatomy)
        snapshot = _state(session, channel).summary_version
        _accept(jobs, channel=channel, question='second', library_selection=physiology)
        assert not ChatMemoryRepository(session).compare_and_set_native_summary(
            access=ACCESS, site=SITE, channel_id=channel, expected_version=snapshot,
            expected_watermark_message_id=None, summary='stale', summary_token_count=1,
            watermark_message_id='old-reply',
        )


@pytest.mark.non_rag_mariadb
def test_summary_cas_checks_captured_selection_epoch(migrated_native_schema):
    channel = f'thread-{uuid4().hex}'
    anatomy = NativeLibrarySelection.from_values(course_ref=ANATOMY, chapter_refs=['chapter:one'])
    physiology = NativeLibrarySelection.from_values(course_ref=PHYSIOLOGY, chapter_refs=['chapter:two'])
    with Session(migrated_native_schema) as session, session.begin():
        _accept(RagChatJobRepository(session), channel=channel, question='first', library_selection=anatomy)
        memory = ChatMemoryRepository(session)
        snapshot = memory.load_native_conversation_memory(access=ACCESS, site=SITE, channel_id=channel)
        _accept(RagChatJobRepository(session), channel=channel, question='second', library_selection=physiology)
        session.flush()
        version = _state(session, channel).summary_version
        assert not memory.compare_and_set_native_summary(
            access=ACCESS, site=SITE, channel_id=channel, expected_version=version,
            expected_watermark_message_id=None, expected_selection_version=snapshot.rag_library_selection_version,
            summary='stale', summary_token_count=1, watermark_message_id='reply',
        )


@pytest.mark.non_rag_mariadb
def test_first_selection_invalidates_unbound_summary_snapshot(migrated_native_schema):
    channel = f'thread-{uuid4().hex}'
    with Session(migrated_native_schema) as session, session.begin():
        memory = ChatMemoryRepository(session)
        memory.ensure_native_conversation_state(access=ACCESS, state_id=deterministic_native_conversation_state_id(SITE, channel), site=SITE, channel_id=channel, enable_default_title=True)
        snapshot = memory.load_native_conversation_memory(access=ACCESS, site=SITE, channel_id=channel)
        selection = NativeLibrarySelection.from_values(course_ref=ANATOMY, chapter_refs=['chapter:one'])
        _accept(RagChatJobRepository(session), channel=channel, question='first', library_selection=selection)
        session.flush()
        assert not memory.compare_and_set_native_summary(
            access=ACCESS, site=SITE, channel_id=channel, expected_version=snapshot.summary_version,
            expected_watermark_message_id=None, summary='unbound stale', summary_token_count=1,
            watermark_message_id='old-reply',
        )
