"""300 questions accepted in the same second (capacity plan 2026-11-09, phase 3.1).

Acceptance takes two MariaDB named locks (the global quota and the owner's).
With a zero wait, a burst found them held for the milliseconds a concurrent
acceptance needed and answered a false "queue is busy" (503).  With
``RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS`` each acceptance waits for the locks in
MariaDB, so the whole burst is accepted.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.crud.jobs import JobQueueFull, RagChatJobAcceptanceCoordinator
from scr.DB.models import RagChatJob
from scr.stores.access.backend_client import StudentAccessContext

pytestmark = pytest.mark.non_rag_mariadb

_BURST = 300
_SITE = "burst.example.invalid"


def _accept(coordinator: RagChatJobAcceptanceCoordinator, index: int, *, wait: float, global_limit: int):
    question = f"Synthetic burst question {index}"
    return coordinator.accept_native_answer(
        access=StudentAccessContext(f"burst-student-{index}@test.invalid", "student", ()),
        job_id=uuid4(), site=_SITE, channel_id=f"burst-dm-{index}", question_message_id=f"burst-q-{index}",
        question=question, question_digest=sha256(question.encode("utf-8")).hexdigest(),
        raven_reply_message_id=None, global_queue_limit=global_limit, owner_queue_limit=8,
        # No library binding: this measures only the quota locks and counts.
        assistant_turn=True, lock_wait_seconds=wait,
    )


def test_three_hundred_simultaneous_acceptances_wait_for_the_locks_and_none_is_refused(migrated_native_schema) -> None:
    coordinator = RagChatJobAcceptanceCoordinator(sessionmaker(bind=migrated_native_schema))
    with ThreadPoolExecutor(max_workers=_BURST) as pool:
        futures = [pool.submit(_accept, coordinator, index, wait=30, global_limit=600) for index in range(_BURST)]
        outcomes = [future.exception() or future.result() for future in futures]
    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert refused == []
    with Session(migrated_native_schema) as session:
        accepted = session.scalar(select(func.count()).select_from(RagChatJob).where(RagChatJob.site == _SITE))
    assert accepted == _BURST


def test_a_genuinely_full_queue_is_still_refused_after_the_wait(migrated_native_schema) -> None:
    coordinator = RagChatJobAcceptanceCoordinator(sessionmaker(bind=migrated_native_schema))
    _accept(coordinator, 0, wait=1, global_limit=1)
    with pytest.raises(JobQueueFull, match="queue is full"):
        _accept(coordinator, 1, wait=1, global_limit=1)
    with pytest.raises(ValueError, match="lock_wait_seconds"):
        _accept(coordinator, 2, wait=121, global_limit=600)


def test_question_quota_is_atomic_across_same_student_acceptances(migrated_native_schema):
    from datetime import UTC, datetime, timedelta
    from threading import Barrier
    from scr.DB.crud.jobs import StudentQuestionQuota, StudentQuestionQuotaExceeded

    coordinator = RagChatJobAcceptanceCoordinator(sessionmaker(bind=migrated_native_schema))
    access = StudentAccessContext(f'quota-{uuid4().hex}@test.invalid', 'student', ())
    gate = Barrier(2)
    quota = StudentQuestionQuota(since=datetime.now(UTC) - timedelta(minutes=5), limit=1)
    def submit(index):
        gate.wait()
        question = f'question {index}'
        try:
            return coordinator.accept_native_answer(
                access=access, job_id=uuid4(), site=_SITE, channel_id=f'quota-{index}',
                question_message_id=f'question-{index}', question=question,
                question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
                global_queue_limit=100, owner_queue_limit=100, lock_wait_seconds=10, question_quota=quota,
            )
        except StudentQuestionQuotaExceeded as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(submit, (1, 2)))
    assert sum(isinstance(result, StudentQuestionQuotaExceeded) for result in outcomes) == 1
    with Session(migrated_native_schema) as session:
        count = session.scalar(select(func.count()).select_from(RagChatJob).where(RagChatJob.owner_user_id == access.user_id))
        assert count == 1


def test_tenth_question_is_shared_by_raven_and_mobile_and_replay_is_free(migrated_native_schema):
    from datetime import UTC, datetime, timedelta
    from threading import Barrier
    from scr.DB.crud import StudentQuestionQuota, StudentQuestionQuotaExceeded
    coordinator = RagChatJobAcceptanceCoordinator(sessionmaker(bind=migrated_native_schema, expire_on_commit=False))
    access = StudentAccessContext(f"shared-{uuid4().hex}@test.invalid", "student", ())
    quota = StudentQuestionQuota(since=datetime.now(UTC) - timedelta(minutes=5), limit=10)
    def accept(index, channel):
        question = f"Synthetic shared question {index}"
        return coordinator.accept_native_answer(
            access=access, job_id=ids[index], site=_SITE, channel_id=channel,
            question_message_id=f"shared-question-{index}", question=question,
            question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
            global_queue_limit=100, owner_queue_limit=100, lock_wait_seconds=10, question_quota=quota,
        )
    ids = [uuid4() for _ in range(11)]
    for index in range(9):
        accept(index, "raven-shared")
    gate = Barrier(2)
    def submit(pair):
        index, channel = pair
        gate.wait()
        try:
            accept(index, channel)
            return index, channel
        except StudentQuestionQuotaExceeded:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, [(9, "raven-shared"), (10, "mobile:" + "a" * 64)]))
    [winner] = [result for result in results if result is not None]
    assert results.count(None) == 1
    assert accept(*winner).id == ids[winner[0]], "replaying at the full quota costs nothing"
    with Session(migrated_native_schema) as session:
        assert session.scalar(select(func.count()).select_from(RagChatJob).where(
            RagChatJob.owner_user_id == access.user_id)) == 10
