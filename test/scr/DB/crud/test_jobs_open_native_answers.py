"""``list_open_native_answers`` / ``cancel_native_answer_for_deleted_source`` (WS2 reconciler).

Real MariaDB only (§5.2): the states, leases and ``accepted_at`` ordering are
the migrated head's.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import OPEN_NATIVE_ANSWER_STATES, RagChatJobRepository
from scr.DB.models import RagChatJob

pytestmark = pytest.mark.non_rag_mariadb

SITE = "synthetic.test"
OWNER = "synthetic.student@example.invalid"


@pytest.fixture(params=[timedelta(), timedelta(days=365)], ids=["current", "one-year-old"])
def now(request):
    return (datetime.now(UTC) - request.param).replace(tzinfo=None, microsecond=0)


def _seed(session, *, now: datetime, state: str, minutes_ago: int, kind: str = "answer", site: str = SITE, lease: bool = False):
    question = f"question {uuid4().hex}"
    job = RagChatJob(
        id=uuid4(), job_key=uuid4().hex * 2, kind=kind, owner_user_id=OWNER, site=site,
        channel_id="dm-open", question_message_id=f"q-{uuid4().hex[:8]}", source_revision=0,
        question=question, question_digest=sha256(question.encode()).hexdigest(), state=state,
        accepted_at=now - timedelta(minutes=minutes_ago), available_at=now - timedelta(minutes=minutes_ago),
        lease_expires_at=now + timedelta(minutes=5) if lease else None,
    )
    session.add(job)
    session.flush()
    return job.id


def test_open_answers_are_listed_oldest_first_for_the_site_only(migrated_native_schema, now) -> None:
    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        old = _seed(session, now=now, state="pending", minutes_ago=30)
        newer = _seed(session, now=now, state="uncertain", minutes_ago=20)
        _seed(session, now=now, state="delivered", minutes_ago=40)
        _seed(session, now=now, state="failed", minutes_ago=40)
        _seed(session, now=now, state="pending", minutes_ago=1)  # inside the grace period
        _seed(session, now=now, state="pending", minutes_ago=50, kind="title")
        _seed(session, now=now, state="pending", minutes_ago=50, site="other.test")
    with Session(engine) as session:
        rows = RagChatJobRepository(session).list_open_native_answers(
            site=SITE, accepted_before=now - timedelta(minutes=5), limit=10
        )
    assert [row.job_id for row in rows] == [old, newer]
    assert {row.state for row in rows} <= OPEN_NATIVE_ANSWER_STATES
    with Session(engine) as session:
        assert len(RagChatJobRepository(session).list_open_native_answers(
            site=SITE, accepted_before=now, limit=1)) == 1
        with pytest.raises(ValueError):
            RagChatJobRepository(session).list_open_native_answers(site=SITE, accepted_before=now, limit=0)


def test_a_deleted_question_cancels_only_an_unclaimed_or_uncertain_job(migrated_native_schema, now) -> None:
    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        pending = _seed(session, now=now, state="pending", minutes_ago=10)
        uncertain = _seed(session, now=now, state="uncertain", minutes_ago=10)
        leased = _seed(session, now=now, state="pending", minutes_ago=10, lease=True)
        generating = _seed(session, now=now, state="generating", minutes_ago=10, lease=True)
        delivered = _seed(session, now=now, state="delivered", minutes_ago=10)
    outcomes = {}
    for job_id in (pending, uncertain, leased, generating, delivered):
        with Session(engine) as session, session.begin():
            outcomes[job_id] = RagChatJobRepository(session).cancel_native_answer_for_deleted_source(job_id=job_id, now=now)
    assert outcomes == {pending: True, uncertain: True, leased: False, generating: False, delivered: False}
    with Session(engine) as session:
        for job_id in (pending, uncertain):
            row = session.get(RagChatJob, job_id)
            assert (row.state, row.failure_kind, row.lease_expires_at) == ("failed", "cancelled", None)
            assert row.completed_at is not None and row.raven_reply_message_id is None
        assert session.get(RagChatJob, generating).state == "generating"
    # Idempotent: a cancelled job is no longer open.
    with Session(engine) as session, session.begin():
        assert RagChatJobRepository(session).cancel_native_answer_for_deleted_source(job_id=pending, now=now) is False


def test_a_deleted_question_can_cancel_an_expired_lease(migrated_native_schema, now) -> None:
    with Session(migrated_native_schema) as session, session.begin():
        leased = _seed(session, now=now, state="pending", minutes_ago=10, lease=True)
    with Session(migrated_native_schema) as session, session.begin():
        assert RagChatJobRepository(session).cancel_native_answer_for_deleted_source(
            job_id=leased, now=now + timedelta(minutes=5)
        ) is True


def test_silent_failures_are_the_recent_unnoticed_kinds_without_a_reply(migrated_native_schema, now) -> None:
    engine = migrated_native_schema
    ids = {}
    with Session(engine) as session, session.begin():
        for kind in ("stale_source", "native_source_stale", "cancelled", "delivery_source_gone", "pre_dispatch_retry_exhausted"):
            ids[kind] = _seed(session, now=now, state="failed", minutes_ago=5)
            row = session.get(RagChatJob, ids[kind])
            row.failure_kind, row.completed_at = kind, now - timedelta(minutes=5)
        replied = _seed(session, now=now, state="failed", minutes_ago=5)
        row = session.get(RagChatJob, replied)
        row.failure_kind, row.completed_at, row.raven_reply_message_id = "cancelled", now, "reply-1"
        old = _seed(session, now=now, state="failed", minutes_ago=500)
        row = session.get(RagChatJob, old)
        row.failure_kind, row.completed_at = "cancelled", now - timedelta(hours=5)
    with Session(engine) as session:
        rows = RagChatJobRepository(session).list_silent_native_failures(
            site=SITE, completed_after=now - timedelta(hours=1), limit=10
        )
    assert {row.job_id for row in rows} == {
        ids["stale_source"], ids["native_source_stale"], ids["cancelled"], ids["delivery_source_gone"],
    }
    assert {row.state for row in rows} == {"failed"}


def test_mobile_jobs_are_never_listed_for_the_raven_reconciler(migrated_native_schema, now) -> None:
    """WS3: a ``mobile:`` channel has no Raven question to re-check and no "⏳" to re-post."""

    from scr.shared.mobile_channel import mobile_channel_id

    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        raven = _seed(session, now=now, state="pending", minutes_ago=30)
        mobile = _seed(session, now=now, state="pending", minutes_ago=30)
        session.get(RagChatJob, mobile).channel_id = mobile_channel_id(SITE, OWNER, "eye-anatomy")
        failed = _seed(session, now=now, state="failed", minutes_ago=30)
        row = session.get(RagChatJob, failed)
        row.channel_id, row.failure_kind = mobile_channel_id(SITE, OWNER, "eye-anatomy"), "cancelled"
        row.completed_at = now - timedelta(minutes=1)
    with Session(engine) as session:
        repository = RagChatJobRepository(session)
        open_rows = repository.list_open_native_answers(site=SITE, accepted_before=now, limit=10)
        silent = repository.list_silent_native_failures(site=SITE, completed_after=now - timedelta(hours=1), limit=10)
    assert [item.job_id for item in open_rows] == [raven]
    assert silent == []
