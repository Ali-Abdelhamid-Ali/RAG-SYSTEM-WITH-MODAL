"""Required real owned MariaDB transaction/lease tests, no SDK or model calls."""
import pytest
from .test_student_feedback_events import check_transaction_revisions,check_claims

@pytest.mark.non_rag_mariadb
def test_actual_mariadb_feedback_and_intents_are_atomic_ordered_and_clearable(migrated_native_schema,monkeypatch):
    check_transaction_revisions(migrated_native_schema,monkeypatch)

@pytest.mark.non_rag_mariadb
def test_actual_mariadb_fences_order_ambiguous_delivery_and_scope_change(migrated_native_schema,monkeypatch):
    check_claims(migrated_native_schema,monkeypatch)


@pytest.mark.non_rag_mariadb
def test_actual_mariadb_concurrent_same_and_changed_ratings_serialize_revisions(migrated_native_schema):
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event
    from .test_student_feedback_events import seed,write
    engine=migrated_native_schema;job,source=seed(engine)
    def update(rating):
        with Session(engine)as session:
            with session.begin():write(session,source,rating)
    with ThreadPoolExecutor(max_workers=2)as pool:list(pool.map(update,['like','like']))
    with Session(engine)as session:
        rows=session.scalars(select(Event).where(Event.job_id==job)).all();assert len(rows)==1 and rows[0].revision==1
    with ThreadPoolExecutor(max_workers=2)as pool:list(pool.map(update,['dislike',None]))
    with Session(engine)as session:
        rows=session.scalars(select(Event).where(Event.job_id==job).order_by(Event.revision)).all()
        assert [r.revision for r in rows]==[1,2,3]and rows[1].supersedes==rows[0].id and rows[2].supersedes==rows[1].id
        assert {rows[1].event_state,rows[2].event_state}=={'set','cleared'}


@pytest.mark.non_rag_mariadb
def test_actual_mariadb_queue_cap_rolls_back_rating_and_intent(migrated_native_schema,monkeypatch):
    from sqlalchemy import select,func
    from sqlalchemy.orm import Session
    from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event
    from scr.DB.models import MessageFeedback
    import scr.DB.crud.student_feedback_events as outbox
    from .test_student_feedback_events import seed,write
    _,source=seed(migrated_native_schema);monkeypatch.setattr(outbox,'QUEUE_CAP',0)
    with Session(migrated_native_schema)as session:
        with pytest.raises(outbox.FeedbackQueueFull):
            with session.begin():write(session,source,'like')
    with Session(migrated_native_schema)as session:
        assert session.scalar(select(func.count()).select_from(Event))==0
        assert session.scalar(select(func.count()).select_from(MessageFeedback))==0


@pytest.mark.non_rag_mariadb
def test_actual_mariadb_concurrent_different_jobs_cannot_exceed_global_cap(migrated_native_schema,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy import select,func
    from sqlalchemy.orm import Session
    from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event
    from scr.DB.models import MessageFeedback
    import scr.DB.crud.student_feedback_events as outbox
    from .test_student_feedback_events import seed,write
    sources=[seed(migrated_native_schema)[1]for _ in range(2)]
    monkeypatch.setattr(outbox,'QUEUE_CAP',1);start=Barrier(2)
    def update(source):
        start.wait(timeout=5)
        try:
            with Session(migrated_native_schema)as session:
                with session.begin():write(session,source,'like')
            return'accepted'
        except outbox.FeedbackQueueFull:return'full'
    with ThreadPoolExecutor(max_workers=2)as pool:outcomes=list(pool.map(update,sources))
    assert sorted(outcomes)==['accepted','full']
    with Session(migrated_native_schema)as session:
        assert session.scalar(select(func.count()).select_from(Event))==1
        assert session.scalar(select(func.count()).select_from(MessageFeedback))==1
