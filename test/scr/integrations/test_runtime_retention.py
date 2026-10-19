"""Real legacy ORM schemas reproduce the live retention column mismatch."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, select

from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.integrations import raven_job_dispatcher as runner
from scr.runner.maintenance import RETENTION, retirement_time, sweep_retired


@pytest.mark.parametrize('model,clock,values', [
    (MessageFeedback, 'created_at', {}),
    (RetrievalResult, 'recorded_at', {'retrieval_request_id': uuid4(), 'provider': 'synthetic',
        'collection_name': 'synthetic', 'chunk_id': 'chunk-a', 'selected_rank': 1}),
    (StudentFeedbackEvent, 'created_at', {'job_id': uuid4(), 'revision': 1, 'event_state': 'active',
        'accepted_at': datetime(2026, 1, 1)}),
])
def test_retired_rows_expire_using_real_model_clocks(world, model, clock, values):
    metadata = MetaData()
    # Copy dependencies too, so the genuine FK schema can compile on SQLite.
    for table in model.metadata.tables.values():
        table.to_metadata(metadata)
    table = model.__table__.to_metadata(MetaData(), name='retired_v1_' + model.__tablename__)
    # Bind the existing referenced tables without altering their DDL.
    for dependency in metadata.tables.values():
        if dependency.name != table.name:
            dependency.to_metadata(table.metadata)
    table.create(world.engine)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with world.sessions.begin() as session:
        for revision, age in enumerate((31, 29), 1):
            identifier = str(uuid4()) if model is StudentFeedbackEvent else uuid4()
            session.execute(table.insert().values(id=identifier, **{**values, **({'revision': revision} if model is StudentFeedbackEvent else {})}, **{clock: now - timedelta(days=age)}))
        sweep_retired(session, now)
        assert len(list(session.scalars(select(table.c.id)))) == 1
        assert session.scalar(select(table.c[clock])) == now - timedelta(days=29)


def test_memory_without_creation_clock_requires_real_cutover(world, monkeypatch, caplog):
    assert 'created_at' not in UserMemoryFact.__table__.c
    table = UserMemoryFact.__table__.to_metadata(MetaData(), name='retired_v1_user_memory_facts')
    table.create(world.engine)
    now = datetime(2026, 11, 20)
    with world.sessions.begin() as session:
        session.execute(table.insert().values(id=uuid4(), record_type='conversation_state', user_id='synthetic',
            raven_site='university.test', raven_channel_id='channel-a', raven_provenance_key='synthetic'))
        monkeypatch.delenv('ASSISTANT_V2_MIGRATED_AT', raising=False)
        counter = RETENTION.labels(table.name, 'migration_timestamp_missing')._value.get()
        sweep_retired(session, now)
        assert RETENTION.labels(table.name, 'migration_timestamp_missing')._value.get() == counter + 1
        assert session.scalar(select(table.c.id)) is not None
        assert 'migration_timestamp_missing' in caplog.text
        monkeypatch.setenv('ASSISTANT_V2_MIGRATED_AT', '2026-10-22T00:00:00+00:00')
        sweep_retired(session, now)  # 29 days: preserve frozen archive.
        assert session.scalar(select(table.c.id)) is not None
        sweep_retired(session, now + timedelta(days=1))
        assert session.scalar(select(table.c.id)) is None


@pytest.mark.parametrize('value', ['', 'bad', '2026-10-22T00:00:00'])
def test_unknown_or_timezone_free_migration_time_is_never_guessed(monkeypatch, value):
    monkeypatch.setenv('ASSISTANT_V2_MIGRATED_AT', value)
    assert retirement_time() is None


def test_sweep_failure_is_metered_retried_and_never_stops_dispatch(monkeypatch, caplog):
    async def scenario():
        stop = asyncio.Event()
        attempts, calls = [], []
        # Use a separate object: patching the global time module would corrupt asyncio.
        clock = iter([0, 61, 61, 122, 122])
        monkeypatch.setattr(runner, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
        def broken(_sessions):
            attempts.append(1)
            raise RuntimeError('PRIVATE_SQL_CANARY')
        async def dispatch():
            calls.append(1)
            if len(calls) == 2:
                stop.set()
            return True
        monkeypatch.setattr(runner, 'sweep', broken)
        metric = runner.SWEEPS.labels('error')._value.get()
        await runner.run(SimpleNamespace(sessions=None, run_once=dispatch), stop=stop)
        assert len(attempts) == len(calls) == 2
        assert runner.SWEEPS.labels('error')._value.get() == metric + 2
    asyncio.run(scenario())
    assert 'PRIVATE_SQL_CANARY' not in caplog.text
    assert 'retry_seconds=60' in caplog.text
