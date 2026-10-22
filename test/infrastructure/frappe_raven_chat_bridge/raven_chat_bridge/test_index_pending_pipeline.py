# ruff: noqa: F811 -- imported native fixture
"""Native/backend integration regressions for the tombstone/catalog backlog."""
import importlib
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bridge.tests.test_v2_files import catalog
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.models import ControlRequest, FilePart
from contracts.assistant_v2.rules import canonical_json, idempotency_key
from scr.shared.service_auth import ServicePurpose
from test.scr.v2_support import World


@pytest.fixture
def backend(site, monkeypatch):
    world = World()
    files = importlib.import_module('raven_chat_bridge.files')

    def exchange(*, purpose, events):
        world.clear_rate()
        request = ControlRequest(contract='assistant-v2', site=site.f.local.site, purpose=purpose,
            poll_nonce='offline-index-regression', events=[event.model_dump(mode='json') for event in events])
        principal = SimpleNamespace(site=site.f.local.site, purpose=ServicePurpose.LIBRARY_ADMIN,
            owner_user_id=None, channel_id=None)
        return world.exchange.exchange(request, principal=principal, request_body=canonical_json(request.model_dump(mode='json')))

    monkeypatch.setattr(files.transport, 'exchange', exchange)
    monkeypatch.setattr(files.transport, 'put_part', lambda part, content: world.library.part(
        FilePart.model_validate(part.model_dump(mode='json')), content))
    try:
        yield world, exchange
    finally:
        world.client.close()
        world.engine.dispose()


def deleted_catalog(site, monkeypatch, tmp_path):
    files, event, _ = catalog(site, monkeypatch, tmp_path)
    site.f.conf['assistant_tombstone_journal_file'] = str(tmp_path / 'tombstones.jsonl')
    files._tombstone(event.catalog)
    row = next(row for row in site.rows[site.storage.OUTBOX].values() if row['event_type'] == 'tombstone')
    return files, files.TombstoneEvent.model_validate_json(row['payload_json']), row


def legacy_tombstone(site, files, event, row):
    key = idempotency_key(site=site.f.local.site, purpose='library-admin', event_type='tombstone',
        identity=event.tombstone.resource_id, revision=event.tombstone.resource_version)
    del site.rows[site.storage.OUTBOX][row['name']]
    event = event.model_copy(update={'event_id': key, 'idempotency_key': key})
    files._queue(event)
    return event, key


def test_native_tombstone_is_accepted_by_backend_then_replayed_as_duplicate(site, monkeypatch, tmp_path, backend):
    _, exchange = backend
    files, event, _ = deleted_catalog(site, monkeypatch, tmp_path)
    first = exchange(purpose='library-admin', events=[event]).acks[0]
    assert first.outcome == 'accepted' and first.code is None
    assert exchange(purpose='library-admin', events=[event]).acks[0].outcome == 'duplicate'
    with pytest.raises(PermissionError):
        # An acknowledged deletion still fences all old native bytes.
        files._upload({'attempt_count': 0, 'source_id': 'PDF'}, SimpleNamespace(catalog=SimpleNamespace(
            resource=site.policy.resources(None, 'C')[0][0], part_count=1)), None, None, float('inf'))


def test_refused_legacy_tombstone_is_requeued_and_fresh_file_upload_reaches_backend(site, monkeypatch, tmp_path, backend):
    world, exchange = backend
    files, event, row = deleted_catalog(site, monkeypatch, tmp_path)
    legacy, old_key = legacy_tombstone(site, files, event, row)
    refusal = exchange(purpose='library-admin', events=[legacy]).acks[0]
    assert refusal.outcome == 'refused' and refusal.code.value == 'idempotency_conflict'
    # A new File version/tuple must progress behind the refused older deletion.
    site.rows['File']['PDF']['modified'] += timedelta(seconds=1)
    site.f.conf.update(assistant_library_push_enabled=True, assistant_generation_enabled=False)
    site.f.db.commit()
    files.pump()
    outbox = site.rows[site.storage.OUTBOX]
    assert outbox[old_key]['state'] == 'retired'
    assert outbox[event.event_id]['state'] == 'pending'
    assert outbox[event.event_id]['payload_json'] == event.model_dump_json()
    fresh = next(row for row in outbox.values() if row['event_type'] == 'catalog' and row['state'] == 'complete')
    assert fresh['attempt_count'] == 1
    from sqlalchemy import select  # noqa: PLC0415 -- cross-boundary SQL readback

    from scr.DB.models.rag_library import RagLibraryJob  # noqa: PLC0415
    with world.sessions() as session:
        jobs = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == 'v2-catalog')).all()
        assert len(jobs) == 1 and jobs[0].state == 'pending'  # Ready for the sandbox, never fake index-ready.
    files.pump()
    assert site.rows[site.storage.OUTBOX][event.event_id]['state'] == 'complete'
    assert site.rows[site.storage.TOMBSTONE]  # Repair never removes a deletion fence.


@pytest.mark.parametrize('mutation', ['missing_fence', 'foreign_key', 'replacement_conflict'])
def test_legacy_repair_refuses_unproven_or_conflicting_events(site, monkeypatch, tmp_path, mutation):
    files, event, row = deleted_catalog(site, monkeypatch, tmp_path)
    legacy, old_key = legacy_tombstone(site, files, event, row)
    if mutation == 'missing_fence':
        site.rows[site.storage.TOMBSTONE].clear()
    elif mutation == 'foreign_key':
        legacy = legacy.model_copy(update={'idempotency_key': 'a' * 64})
    else:
        files._queue(event)
        site.rows[site.storage.OUTBOX][event.event_id]['payload_digest'] = 'a' * 64
    with pytest.raises(PermissionError):
        files._repair_tombstone(site.rows[site.storage.OUTBOX][old_key], legacy)
    assert site.rows[site.storage.OUTBOX][old_key]['state'] == 'pending'


def test_failed_event_defers_without_blocking_fresh_catalog_or_logging_text(site, monkeypatch, tmp_path, caplog):
    files, event, row = deleted_catalog(site, monkeypatch, tmp_path)
    site.rows['File']['PDF']['modified'] += timedelta(seconds=1)
    site.f.conf['assistant_library_push_enabled'] = True
    site.f.db.commit()
    exchange = []

    def ack(value):
        exchange.append(value.type)
        if value.type == 'tombstone':
            raise ValueError('PRIVATE_PROVIDER_BODY_CANARY')

    monkeypatch.setattr(files, '_ack', ack)
    monkeypatch.setattr(files.transport, 'put_part', lambda *_: None)
    files.pump()
    assert exchange == ['tombstone', 'catalog', 'upload-complete']
    failed = site.rows[site.storage.OUTBOX][row['name']]
    assert failed['state'] == 'pending' and failed['last_code'] == 'unavailable'
    assert site.storage.milliseconds(failed['next_attempt_at']) > site.storage.now_ms()
    assert any(row['event_type'] == 'catalog' and row['state'] == 'complete' for row in site.rows[site.storage.OUTBOX].values())
    files.pump()
    assert exchange.count('tombstone') == 1  # Respect the durable retry window.
    assert 'PRIVATE_PROVIDER_BODY_CANARY' not in caplog.text + str(site.rows)
    assert event.tombstone.resource_id in {row['scope_id'] for row in site.rows[site.storage.TOMBSTONE].values()}


def test_stale_leader_cannot_repair_or_dispatch_backlog(site, monkeypatch, tmp_path):
    files, event, row = deleted_catalog(site, monkeypatch, tmp_path)
    _, old_key = legacy_tombstone(site, files, event, row)
    site.f.conf['assistant_library_push_enabled'] = True
    site.f.db.commit()

    def stale(*_):
        raise ValueError('stale_revision')

    monkeypatch.setattr(files.control, '_check_fence', stale)
    monkeypatch.setattr(files, '_ack', lambda *_: pytest.fail('stale leader sent an event'))
    files.pump()
    assert site.rows[site.storage.OUTBOX][old_key]['state'] == 'pending'
    assert event.event_id not in site.rows[site.storage.OUTBOX]
