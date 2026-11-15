"""Trace export holds a subject fence until the SDK queue finishes."""
import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from scr.trace_export import BoundedIngestionTraceSink
from scr.trace_writer_fence import TraceWriterFence
from test.scr import test_trace_export as fixtures


class Barrier:
    def __init__(self): self.held = False; self.allow = True
    def acquire_worker(self, *, site, owner_user_id, identity_epoch):
        if not self.allow: return None
        self.held = True
        return SimpleNamespace(close=lambda: setattr(self, 'held', False))


class Exporter:
    def __init__(self): self.started = Event(); self.release = Event(); self.traces = []
    def export_sync(self, trace): self.traces.append(trace)
    def flush_pending(self): self.started.set(); self.release.wait(5)
    def export_private(self, trace, **kwargs):
        try: self.export_sync(trace)
        finally: self.flush_pending()


def test_answer_timeout_keeps_fence_until_delayed_sdk_flush():
    async def exercise():
        record = fixtures.record(identity_epoch='a'*64); loader = fixtures.DictLoader({record.job_id: record})
        exporter = Exporter(); barrier = Barrier()
        sink = fixtures.sink(loader, exporter, timeout=0.05)
        sink.set_retirement_fence(TraceWriterFence(barrier, ledger=Mock()))
        sink.submit_job_completed(record.job_id)
        await sink.drain_once()
        assert exporter.started.is_set() and barrier.held
        exporter.release.set()
        for _ in range(50):
            if not barrier.held: break
            await asyncio.sleep(.01)
        assert not barrier.held and len(exporter.traces) == 1
    asyncio.run(exercise())


def test_answer_retirement_or_missing_job_never_exports():
    async def exercise():
        record = fixtures.record(identity_epoch='a'*64); loader = fixtures.DictLoader({record.job_id: record})
        exporter = Exporter(); barrier = Barrier(); barrier.allow = False
        sink = fixtures.sink(loader, exporter); sink.set_retirement_fence(TraceWriterFence(barrier, ledger=Mock()))
        sink.submit_job_completed(record.job_id); await sink.drain_once()
        assert not exporter.traces
        barrier.allow = True
        loader.load_job_trace = Mock(side_effect=[record, None])
        sink.submit_job_completed(record.job_id); await sink.drain_once()
        assert not exporter.traces and not barrier.held
    asyncio.run(exercise())


def test_private_ingestion_requires_stable_reservation_and_holds_until_flush():
    record = fixtures.ingestion_record(scope='private')
    exporter = Exporter(); exporter.release.set(); barrier = Barrier()
    fence = TraceWriterFence(barrier, ledger=Mock())
    fence.ingestion_identity_reader = Mock(return_value=None)
    sink = BoundedIngestionTraceSink(exporter=exporter, redactor=fixtures.redactor(), capacity=2)
    sink.set_retirement_fence(fence); sink.submit_ingestion(record); sink.drain_once()
    assert not exporter.traces and not barrier.held
    fence.ingestion_identity_reader = Mock(side_effect=[('site', 'a'*64), ('site', 'b'*64)])
    sink.submit_ingestion(record); sink.drain_once()
    assert not exporter.traces and not barrier.held
    fence.ingestion_identity_reader = Mock(return_value=('site', 'a'*64))
    sink.submit_ingestion(record); sink.drain_once()
    assert len(exporter.traces) == 1 and exporter.started.is_set() and not barrier.held


def test_missing_ingestion_reader_refuses_without_acquiring_or_emitting():
    record = fixtures.ingestion_record(scope='private')
    barrier = Barrier(); emitter = Mock()
    assert TraceWriterFence(barrier, ledger=Mock()).ingestion(record, emitter) is False
    emitter.assert_not_called()
    assert not barrier.held


def test_real_reservation_identity_and_changed_owner_drop(tmp_path):
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from scr.DB.models.private_upload_reservation import PrivateUploadReservation
    from scr.DB.models.rag_library import RagLibraryResource
    engine = create_engine('sqlite:///' + str(tmp_path/'db'))
    @event.listens_for(engine, 'connect')
    def collation(connection, _):
        connection.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
    for model in (PrivateUploadReservation, RagLibraryResource): model.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    record = fixtures.ingestion_record(scope='private', owner_user_id='student@example.invalid')
    with sessions.begin() as session:
        session.add(RagLibraryResource(id=record.resource_id, scope='private', owner_user_id=record.owner_user_id,
            owner_identity_epoch='a'*64, course_ref='course', title='synthetic', created_by_user_id=record.owner_user_id))
        session.add(PrivateUploadReservation(version_id=record.version_id, resource_id=record.resource_id,
            site='site', owner_user_id=record.owner_user_id, identity_epoch='a'*64,
            relative_path='private/synthetic', state='attached'))
    from scr.stores.library.trace_ingestion_identity import IngestionTraceIdentity
    barrier = Barrier(); fence = TraceWriterFence(barrier, ingestion_identity_reader=IngestionTraceIdentity(sessions), ledger=Mock()); exported = []
    assert fence.ingestion(record, lambda value: exported.append((value.identity_site, value.identity_epoch)))
    assert exported == [('site', 'a'*64)]
    with sessions.begin() as session:
        session.get(PrivateUploadReservation, record.version_id).owner_user_id = 'other@example.invalid'
    assert not fence.ingestion(record, lambda value: exported.append(value))
    assert len(exported) == 1
    engine.dispose()


def test_langsmith_flush_waits_without_timeout():
    from scr.trace_langsmith import LangSmithSettings, LangSmithTraceExporter
    client = Mock()
    exporter = LangSmithTraceExporter(LangSmithSettings(endpoint='https://example.invalid', api_key='synthetic'),
                                      client_factory=lambda settings: client)
    exporter.flush_pending()
    client.flush.assert_called_once_with()


def test_partial_export_failure_still_flushes_before_releasing_fence():
    async def exercise():
        record = fixtures.record(identity_epoch='a'*64); loader = fixtures.DictLoader({record.job_id: record})
        barrier = Barrier()
        class PartialExporter(Exporter):
            def export_sync(self, trace):
                super().export_sync(trace)
                raise RuntimeError('after a partial enqueue')
        exporter = PartialExporter(); exporter.release.set()
        sink = fixtures.sink(loader, exporter)
        sink.set_retirement_fence(TraceWriterFence(barrier, ledger=Mock()))
        sink.submit_job_completed(record.job_id); await sink.drain_once()
        assert exporter.started.is_set() and not barrier.held
        assert sink.counters.failed == 1
    asyncio.run(exercise())
