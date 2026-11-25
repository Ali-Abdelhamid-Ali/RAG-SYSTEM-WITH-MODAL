"""R5 ``count_student_questions_since`` / ``answer_job_exists`` and B3 ``list_native_answers_waiting_for_model``.

Real MariaDB only (§5.2): the ``owner_user_id`` collation, the
``accepted_at`` precision and the states are the migrated head's.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import MODEL_COLD_START_FAILURE_KIND, RagChatJobRepository
from scr.DB.models import RagChatJob
from scr.shared.mobile_channel import MOBILE_CHANNEL_PREFIX

pytestmark = pytest.mark.non_rag_mariadb

@pytest.fixture(params=[timedelta(), timedelta(days=365)], ids=["current", "one-year-old"])
def now(request):
    return (datetime.now(UTC) - request.param).replace(tzinfo=None, microsecond=0)


def _seed(session, *, now: datetime, owner: str, site: str, minutes_ago: int, state: str = "pending", kind: str = "answer",
          answer_reason: str | None = None, failure_kind: str | None = None, channel: str = "dm-rate"):
    question = f"question {uuid4().hex}"
    job = RagChatJob(
        id=uuid4(), job_key=uuid4().hex * 2, kind=kind, owner_user_id=owner, site=site,
        channel_id=channel, question_message_id=f"q-{uuid4().hex[:8]}", source_revision=0,
        question=question, question_digest=sha256(question.encode()).hexdigest(), state=state,
        accepted_at=now - timedelta(minutes=minutes_ago), available_at=now - timedelta(minutes=minutes_ago),
        answer_reason=answer_reason, failure_kind=failure_kind,
    )
    session.add(job)
    session.flush()
    return job.id


def test_the_question_count_is_both_channels_and_never_a_command(migrated_native_schema, now) -> None:
    owner = f"rate.{uuid4().hex[:8]}@example.invalid"
    site = "rate.test"
    with Session(migrated_native_schema) as session, session.begin():
        raven = _seed(session, now=now, owner=owner, site=site, minutes_ago=1)
        _seed(session, now=now, owner=owner, site=site, minutes_ago=2, state="delivered",
              channel=MOBILE_CHANNEL_PREFIX + "a" * 64)
        _seed(session, now=now, owner=owner, site=site, minutes_ago=3, state="failed", failure_kind="cancelled")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=4, answer_reason="assistant_command")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=4, answer_reason="assistant_command_image")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=4, kind="title")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=4, state="delivered", answer_reason="model")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=30)  # outside the window
        _seed(session, now=now, owner="someone.else@example.invalid", site=site, minutes_ago=1)
    since = now - timedelta(minutes=10)
    with Session(migrated_native_schema) as session:
        jobs = RagChatJobRepository(session)
        assert jobs.count_student_questions_since(owner_user_id=owner, since=since) == 4
        assert jobs.count_student_questions_since(owner_user_id=owner, since=now - timedelta(minutes=4)) == 4
        assert jobs.count_student_questions_since(owner_user_id=owner, since=now - timedelta(minutes=4) + timedelta(seconds=1)) == 3
        # PAD SPACE: a trailing space is another identity, never a match (``validate_access_user_id`` refuses it).
        with pytest.raises(ValueError):
            jobs.count_student_questions_since(owner_user_id=owner + " ", since=since)
        assert jobs.answer_job_exists(job_id=raven) is True
        assert jobs.answer_job_exists(job_id=uuid4()) is False


def test_only_raven_answers_waiting_for_a_cold_model_are_listed(migrated_native_schema, now) -> None:
    owner = f"cold.{uuid4().hex[:8]}@example.invalid"
    site = f"cold-{uuid4().hex[:8]}.test"
    with Session(migrated_native_schema) as session, session.begin():
        oldest = _seed(session, now=now, owner=owner, site=site, minutes_ago=5, failure_kind=MODEL_COLD_START_FAILURE_KIND)
        claimed = _seed(session, now=now, owner=owner, site=site, minutes_ago=4, state="processing",
                        failure_kind=MODEL_COLD_START_FAILURE_KIND)
        _seed(session, now=now, owner=owner, site=site, minutes_ago=3, failure_kind="model_capacity")
        _seed(session, now=now, owner=owner, site=site, minutes_ago=3)  # not waiting
        generating = _seed(session, now=now, owner=owner, site=site, minutes_ago=3, state="generating",
                           failure_kind=MODEL_COLD_START_FAILURE_KIND)
        _seed(session, now=now, owner=owner, site=site, minutes_ago=3, failure_kind=MODEL_COLD_START_FAILURE_KIND,
              channel=MOBILE_CHANNEL_PREFIX + "b" * 64)
        _seed(session, now=now, owner=owner, site="elsewhere.test", minutes_ago=3, failure_kind=MODEL_COLD_START_FAILURE_KIND)
    with Session(migrated_native_schema) as session:
        jobs = RagChatJobRepository(session)
        rows = jobs.list_native_answers_waiting_for_model(site=site, limit=10)
        assert [(row.job_id, row.failure_kind) for row in rows] == [
            (oldest, MODEL_COLD_START_FAILURE_KIND), (claimed, MODEL_COLD_START_FAILURE_KIND)]
        assert [row.job_id for row in jobs.list_native_answers_waiting_for_model(site=site, limit=1)] == [oldest]
        assert jobs.is_waiting_for_model(job_id=oldest) is True
        assert jobs.is_waiting_for_model(job_id=generating) is False
        assert jobs.is_waiting_for_model(job_id=uuid4()) is False
        with pytest.raises(ValueError):
            jobs.list_native_answers_waiting_for_model(site=site, limit=0)
    with Session(migrated_native_schema) as session, session.begin():
        session.get(RagChatJob, oldest).failure_kind = None  # generation started (``mark_generation_started``)
    with Session(migrated_native_schema) as session:
        assert RagChatJobRepository(session).is_waiting_for_model(job_id=oldest) is False
