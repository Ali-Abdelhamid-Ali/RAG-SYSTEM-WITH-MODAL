# ruff: noqa: F811
"""Deterministic queue/lease timing, using the backend's pending-event replay."""
import importlib
import json
import types
from pathlib import Path

import pytest

from bridge.tests.test_permit_queue_cadence import native_checkpoint
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site  # noqa: F401


def virtual_clock(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    initial = site.storage.now_ms()
    elapsed = [0]

    def advance(seconds):
        elapsed[0] += round(seconds * 1000)

    monkeypatch.setattr(site.storage, 'now_ms', lambda: initial + elapsed[0])
    monkeypatch.setattr(control, 'time', types.SimpleNamespace(monotonic=lambda: elapsed[0] / 1000, sleep=advance))
    return advance


def response(site, *, outgoing=(), incoming=()):
    models = importlib.import_module('raven_chat_bridge.v2_models')
    return models.ControlResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce='synthetic-poll-0001',
        request_digest='a' * 64, cursor='synthetic-cursor', more=False, events=list(incoming),
        acks=[models.EventAck(event_id=e['event_id'] if isinstance(e, dict) else e.event_id,
            idempotency_key=e['idempotency_key'] if isinstance(e, dict) else e.idempotency_key,
            outcome='accepted') for e in outgoing])


def peer(site, monkeypatch, checkpoint, *, retired=False):
    transport = importlib.import_module('raven_chat_bridge.transport')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    calls, consumed = [], []
    evidence = json.loads((Path(__file__).parent / 'fixtures/control_queue_latency_evidence.json').read_text())
    cleanup = evidence['commissioning25_native_cleanup']
    assert cleanup['messages_remaining'] == 0 and cleanup['deleted_native_records']['outbox'] == 6
    retained = next(job for job in evidence['backend_ledger']['jobs'] if job[0] == cleanup['job_id'])
    assert retained[3] == 'cancelled'
    orphan = models.JobStatus(event_id='retired-status', binding=checkpoint.binding.model_copy(
        update={'job_id': retained[0], 'source_id': retained[1], 'source_revision': retained[2]}), status='cancelled')

    def exchange(**kw):
        calls.append(kw)
        for event in kw['events']:
            if isinstance(event, dict) and event['type'] == 'decision':
                consumed.append((event, site.storage.now_ms()))
        incoming = ([] if consumed else [checkpoint]) + ([orphan] if retired else [])
        return response(site, outgoing=kw['events'], incoming=incoming)

    monkeypatch.setattr(transport, 'exchange', exchange)
    return calls, consumed


@pytest.mark.parametrize('purpose', ['jobs', 'chat-metadata'])
def test_every_control_insert_registers_only_after_commit_wake(site, purpose):
    site.storage.insert(site.storage.OUTBOX, 'new-event', site=site.f.local.site, purpose=purpose)
    assert not any(x[0] == 'enqueue' for x in site.trace)
    assert len(site.f.db.after_commit.callbacks) == 1
    site.f.db.commit()
    queued = [x[2] for x in site.trace if x[0] == 'enqueue']
    assert len(queued) == 1
    assert queued[0]['queue'] == 'ai_chat' and queued[0]['deduplicate'] and queued[0]['at_front']
    assert queued[0]['job_id'].endswith(':event')


def test_rollback_discards_wake_and_file_queue_is_never_woken_by_control_hook(site):
    question_outbox(site)
    site.f.db.rollback()
    site.f.db.commit()
    assert not any(x[0] == 'enqueue' for x in site.trace)
    site.storage.insert(site.storage.OUTBOX, 'catalog', site=site.f.local.site, purpose='library-admin')
    site.f.db.commit()
    assert not any(x[0] == 'enqueue' for x in site.trace)


def test_duplicate_wakes_are_bounded_and_started_pump_cannot_swallow_event(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    virtual_clock(site, monkeypatch)
    control.pump()  # empty/idle pump stops, watchdog is not needed to restart it
    assert not any(x[0] == 'enqueue' for x in site.trace)
    rq = {'assistant-control:' + site.f.local.site + ':0': 'started'}
    locks = []
    original_enqueue = site.f.enqueue

    class Lock:
        def __enter__(self):
            locks.append(True)
        def __exit__(self, *_args):
            locks.pop()

    def enqueue(_method, **kw):
        assert locks and kw['deduplicate']
        if rq.get(kw['job_id']) not in ('queued', 'started'):
            rq[kw['job_id']] = 'queued'

    monkeypatch.setattr(site.f.cache, 'lock', lambda *_args, **_kwargs: Lock())
    monkeypatch.setattr(site.f, 'enqueue', enqueue)
    doc = types.SimpleNamespace(site=site.f.local.site, purpose='chat-metadata')
    for _ in range(100):
        site.events.control_created(doc)
    site.f.db.commit()
    assert list(rq.values()).count('queued') == 1
    assert rq['assistant-control:' + site.f.local.site + ':event'] == 'queued'
    monkeypatch.setattr(site.f, 'enqueue', original_enqueue)
    _, cp = native_checkpoint(site)
    _, consumed = peer(site, monkeypatch, cp)
    site.f.db.commit()
    control.pump()
    assert consumed[0][1] - consumed[0][0]['decision']['permit']['issued_at_ms'] == 250


@pytest.mark.parametrize('stage', ['scope', 'text-rerank'])
@pytest.mark.parametrize('exhaust_budget', [False, True])
def test_fresh_decision_dispatched_within_two_seconds_even_at_budget_boundary(site, monkeypatch, stage, exhaust_budget):
    control, cp = native_checkpoint(site, stage=stage)
    advance = virtual_clock(site, monkeypatch)
    _, consumed = peer(site, monkeypatch, cp, retired=True)
    if exhaust_budget:
        original = control.decision

        def decision(checkpoint):
            advance(12.1)  # native gate finishes just beyond pump work budget
            return original(checkpoint)

        monkeypatch.setattr(control, 'decision', decision)
    site.f.db.commit()
    control.pump()
    assert len(consumed) == 1
    event, dispatched = consumed[0]
    assert 0 <= dispatched - event['decision']['permit']['issued_at_ms'] <= 2000
    row = site.storage.row(site.storage.INBOX, site.storage.identity('checkpoint', site.f.local.site, cp.checkpoint_id))
    observed = json.loads(row['creation_metadata_json'])
    assert observed['decision_to_dispatch_ms'] == 250
    assert observed['received_at_ms'] >= cp.requested_at_ms
    assert observed['ack_at_ms'] >= observed['dispatch_at_ms']
    assert any(x[0] == 'enqueue' and x[2]['job_id'].endswith(':1') for x in site.trace)
    assert not [r for r in site.rows[site.storage.INBOX].values() if r.get('leadership_owner')]
    assert not site.rows.get(site.storage.VAULT)
    logs = [x[1] for x in site.trace if x[0] == 'observation']
    assert any(x['event'] == 'control_event_refused' for x in logs)
    assert 'question a' not in json.dumps(logs) and A not in json.dumps(logs) and B not in json.dumps(logs)


def test_busy_metadata_leader_defers_gate_without_minting_stranded_permit(site, monkeypatch):
    control, cp = native_checkpoint(site)
    advance = virtual_clock(site, monkeypatch)
    _, consumed = peer(site, monkeypatch, cp)
    stream = control._stream(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'other-worker')
    site.f.db.commit()
    control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'jobs', 'new-worker')
    assert not consumed
    assert not [r for r in site.rows[site.storage.INBOX].values() if r.get('record_kind') == 'permit']
    assert control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'new-worker') is None
    # Only a genuinely crashed worker requires the lease timeout. Fresh policy
    # is read after takeover; a permit isn't cached through that recovery wait.
    advance(35)
    control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'new-worker')
    assert consumed[0][1] - consumed[0][0]['decision']['permit']['issued_at_ms'] == 250
    assert site.storage.row(site.storage.INBOX, stream[0])['fence'] == stream[1] + 1


def test_caught_transport_failure_releases_own_lease_without_waiting_35_seconds(site, monkeypatch):
    control, cp = native_checkpoint(site)
    virtual_clock(site, monkeypatch)
    transport = importlib.import_module('raven_chat_bridge.transport')
    site.f.db.commit()
    monkeypatch.setattr(transport, 'exchange', lambda **_kwargs: (_ for _ in ()).throw(OSError('BODY CANARY')))
    with pytest.raises(OSError):
        control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'first')
    name = site.storage.identity('stream', site.f.local.site, cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata')
    saved = site.storage.row(site.storage.INBOX, name)
    assert saved['leadership_until'] is None and saved.get('cursor') is None
    _, consumed = peer(site, monkeypatch, cp)
    control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'second')
    assert consumed[0][1] - consumed[0][0]['decision']['permit']['issued_at_ms'] == 250
    assert 'BODY CANARY' not in json.dumps(site.trace, default=str)


def test_lost_fence_never_advances_cursor_sends_decision_or_releases_new_leader(site, monkeypatch):
    control, cp = native_checkpoint(site)
    virtual_clock(site, monkeypatch)
    transport = importlib.import_module('raven_chat_bridge.transport')
    site.f.db.commit()

    def lost(**_kwargs):
        name = site.storage.identity('stream', site.f.local.site, cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata')
        row = site.rows[site.storage.INBOX][name]
        row.update(leadership_owner='replacement', fence=row['fence'] + 1)
        site.f.db.commit()
        return response(site, incoming=[cp])

    monkeypatch.setattr(transport, 'exchange', lost)
    with pytest.raises(ValueError, match='stale_revision'):
        control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'old')
    row = next(r for r in site.rows[site.storage.INBOX].values() if r.get('record_kind') == 'control-state')
    assert row['leadership_owner'] == 'replacement' and row.get('cursor') is None
    assert not [r for r in site.rows[site.storage.INBOX].values() if r.get('record_kind') == 'permit']


@pytest.mark.parametrize('exhaust_budget', [False, True])
def test_one_second_generation_permit_is_flushed_before_next_poll(site, monkeypatch, tmp_path, exhaust_budget):
    _, control, models, _, result, _ = sealed(site, tmp_path)
    advance = virtual_clock(site, monkeypatch)
    cp = models.CheckpointRequest(event_id='generation-event', checkpoint_id='generation-flush', binding=result.binding,
        stage='generation', dependency_hash=result.dependency_hash, dependencies=result.manifest.dependencies,
        requested_at_ms=site.storage.now_ms(), deadline_ms=site.storage.now_ms() + 65_000)
    _, consumed = peer(site, monkeypatch, cp, retired=True)
    if exhaust_budget:
        original = control.decision

        def decision(checkpoint):
            advance(12.1)
            return original(checkpoint)

        monkeypatch.setattr(control, 'decision', decision)
    site.f.db.commit()
    control.pump()
    permit = consumed[0][0]['decision']['permit']
    assert permit['start_before_ms'] - permit['issued_at_ms'] == 1000
    assert consumed[0][1] - permit['issued_at_ms'] == 250
    assert not site.rows.get(site.storage.VAULT)


@pytest.mark.parametrize('kind', ['checkpoint', 'result'])
def test_unbound_peer_event_is_refused_without_grant_or_result_write(site, monkeypatch, tmp_path, kind):
    _, control, _, _, result, _ = sealed(site, tmp_path)
    _, cp = native_checkpoint(site)
    virtual_clock(site, monkeypatch)
    transport = importlib.import_module('raven_chat_bridge.transport')
    event = cp if kind == 'checkpoint' else result
    # Keep the complete wire binding/manifest valid, as for a retained backend
    # result after native cleanup. Schema validation must not be bypassed.
    site.rows[site.storage.OUTBOX].clear()
    before = {k: set(v) for k, v in site.rows.items()}
    monkeypatch.setattr(transport, 'exchange', lambda **_kwargs: response(site, incoming=[event]))
    site.f.db.commit()
    control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'leader')
    assert set(site.rows.get(site.storage.VAULT, {})) == before.get(site.storage.VAULT, set())
    assert set(site.rows[site.storage.OUTBOX]) == before[site.storage.OUTBOX]
    assert not [r for r in site.rows[site.storage.INBOX].values() if r.get('job_id') == 'unknown-job']
    assert any(x[0] == 'observation' and x[1]['event'] == 'control_event_refused' for x in site.trace)


def test_pump_services_other_channel_before_repeated_status_batch(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    virtual_clock(site, monkeypatch)
    question_outbox(site)
    site.f.session.user = B
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'q-b'))
    transport = importlib.import_module('raven_chat_bridge.transport')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    calls = []

    def exchange(**kw):
        calls.append((kw['channel'], kw['purpose']))
        row = next(r for r in site.rows[site.storage.OUTBOX].values() if r['channel_id'] == kw['channel'])
        repeated = models.JobStatus(event_id='repeated-status', binding=control.binding_for(row), status='accepted')
        return response(site, outgoing=kw['events'], incoming=[repeated])

    monkeypatch.setattr(transport, 'exchange', exchange)
    site.f.db.commit()
    control.pump()
    assert calls == [('dm-a', 'chat-metadata'), ('dm-a', 'jobs'), ('dm-b', 'chat-metadata'), ('dm-b', 'jobs')]


def test_spacing_that_outlives_permit_refuses_bytes_instead_of_extending_grant(site, monkeypatch):
    control, cp = native_checkpoint(site)
    advance = virtual_clock(site, monkeypatch)
    delays = [0.25, 31]
    monkeypatch.setattr(control.time, 'sleep', lambda _delay: advance(delays.pop(0)))
    _, consumed = peer(site, monkeypatch, cp)
    site.f.db.commit()
    control._send(cp.binding.owner_pseudonym, cp.binding.channel_id, 'chat-metadata', 'leader')
    decisions = [r for r in site.rows[site.storage.OUTBOX].values() if r['event_type'] == 'decision']
    assert decisions[0]['state'] == 'expired' and decisions[0]['attempt_count'] == 0
    assert not consumed


def test_commit_after_idle_event_scan_cannot_be_swallowed_by_started_wake(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    virtual_clock(site, monkeypatch)
    event_id = 'assistant-control:' + site.f.local.site + ':event'
    rq = {event_id: 'started'}
    original_get_all = site.f.get_all

    def enqueue(_method, **kw):
        if rq.get(kw['job_id']) not in ('queued', 'started'):
            rq[kw['job_id']] = 'queued'

    def read(doctype, **kw):
        result = original_get_all(doctype, **kw)
        if doctype == site.storage.OUTBOX and kw.get('filters', {}).get('event_type') == 'submit':
            monkeypatch.setattr(site.f, 'get_all', original_get_all)
            question_outbox(site)  # commit races immediately after the empty scan
            site.f.db.commit()
            assert rq == {event_id: 'started'}  # native dedup swallowed this wake
        return result

    monkeypatch.setattr(site.f, 'enqueue', enqueue)
    monkeypatch.setattr(site.f, 'get_all', read)
    control.pump(event_wake=True)
    successor = 'assistant-control:' + site.f.local.site + ':1'
    assert rq[successor] == 'queued'  # no minute watchdog needed
    _, cp = native_checkpoint(site)
    _, consumed = peer(site, monkeypatch, cp)
    site.f.db.commit()
    rq[event_id] = 'finished'
    control.pump(slot=1)
    assert consumed[0][1] - consumed[0][0]['decision']['permit']['issued_at_ms'] == 250
