"""The acceptance limits count only work the dispatcher can still do (2026-11-10).

Production: 7 ``uncertain`` summaries of the test student (2026-11-05..09)
counted against the per-student limit of 8, so a second open question was
refused with 503. An ``uncertain`` job is quarantined -- no worker claims it
-- and a summary has no way out of it, so it must not hold a slot.
"""
from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import QUEUE_CAPACITY_FREE_STATES, JobQueueFull, RagChatJobRepository
from scr.stores.access.backend_client import StudentAccessContext


def _accept(session: Session, access: StudentAccessContext, *, owner_limit: int, global_limit: int = 10_000):
    job_id = uuid4()
    question = f"synthetic capacity question {job_id.hex}"
    return RagChatJobRepository(session).accept_native_answer_in_transaction(
        access=access, job_id=job_id, site="synthetic-capacity.test", channel_id=f"thread-{job_id.hex}",
        question_message_id=f"source-{job_id.hex}", source_revision=1, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=global_limit, owner_queue_limit=owner_limit,
    )


def _set_state(engine, job_ids, state: str) -> None:
    from scr.DB.models import RagChatJob

    with Session(engine) as session:
        for job_id in job_ids:
            session.get(RagChatJob, job_id).state = state
        session.commit()


def test_the_free_states_are_the_finished_and_the_quarantined():
    assert QUEUE_CAPACITY_FREE_STATES == {"delivered", "failed", "uncertain"}


@pytest.mark.non_rag_mariadb
def test_uncertain_jobs_do_not_hold_a_students_slots(migrated_native_schema):
    access = StudentAccessContext(f"capacity.{uuid4().hex[:8]}@example.invalid", "student", ())
    with Session(migrated_native_schema) as session:
        held = [_accept(session, access, owner_limit=2).id for _ in range(2)]
        session.commit()
    # Both slots are held by open work: a third question is refused.
    with Session(migrated_native_schema) as session, pytest.raises(JobQueueFull):
        _accept(session, access, owner_limit=2)
    # Quarantined, they hold nothing: the student can ask again.
    _set_state(migrated_native_schema, held, "uncertain")
    with Session(migrated_native_schema) as session:
        _accept(session, access, owner_limit=2)
        _accept(session, access, owner_limit=2)
        session.commit()
    with Session(migrated_native_schema) as session, pytest.raises(JobQueueFull):
        _accept(session, access, owner_limit=2)


@pytest.mark.non_rag_mariadb
def test_open_work_still_counts(migrated_native_schema):
    access = StudentAccessContext(f"capacity.{uuid4().hex[:8]}@example.invalid", "student", ())
    with Session(migrated_native_schema) as session:
        held = _accept(session, access, owner_limit=1).id
        session.commit()
    for state in ("pending", "processing", "generating", "answered", "delivering"):
        _set_state(migrated_native_schema, [held], state)
        with Session(migrated_native_schema) as session, pytest.raises(JobQueueFull):
            _accept(session, access, owner_limit=1)
