# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Wake intent is canary-only metadata; web calls never perform inference."""
import base64
import importlib
import json
import secrets
from pathlib import Path

import pytest

from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.wake_auth import headers


def test_wake_default_off_has_no_outbox_queue_or_http(site):
    wake = importlib.import_module('raven_chat_bridge.provisioning')
    wake.wake_intent(A, 'dm-a')
    assert not site.rows.get(site.storage.OUTBOX)


def test_wake_intent_commits_metadata_only_and_rate_limits_student(site, monkeypatch):
    wake = importlib.import_module('raven_chat_bridge.provisioning')
    site.f.conf['assistant_wake_enabled'] = True
    queued = []
    monkeypatch.setattr(site.f, 'enqueue', lambda *a, **kw: queued.append((a, kw)), raising=False)
    for _ in range(3): wake.wake_intent(A, 'dm-a')
    assert len(queued) == 1 and queued[0][1]['queue'] == 'ai_chat'
    assert queued[0][1]['enqueue_after_commit'] is True
    rows = list(site.rows[site.storage.OUTBOX].values())
    assert len(rows) == 2
    payloads = json.dumps(rows, default=str)
    assert A not in payloads and 'question' not in payloads and 'permit' not in payloads
    now = site.storage.now_ms()
    monkeypatch.setattr(site.storage, 'now_ms', lambda: now + 600_001)
    wake.wake_intent(A, 'dm-a')
    assert len(queued) == 2


def test_wake_global_limit_and_canary_membership_are_fail_closed(site, monkeypatch):
    wake = importlib.import_module('raven_chat_bridge.provisioning')
    site.f.conf['assistant_wake_enabled'] = True
    monkeypatch.setattr(site.f, 'enqueue', lambda *a, **kw: None, raising=False)
    wake.wake_intent(A, 'dm-a')
    name = site.storage.identity('wake-global', site.f.local.site)
    row = site.rows[site.storage.OUTBOX][name]
    row['payload_json'] = json.dumps({'times': [site.storage.now_ms()] * 60})
    wake.wake_intent(B, 'dm-b')
    assert len(site.rows[site.storage.OUTBOX]) == 2
    with pytest.raises(PermissionError): wake.wake_intent(B, 'dm-a')


def test_worker_coalesces_intents_and_never_creates_permits(site, monkeypatch):
    wake = importlib.import_module('raven_chat_bridge.provisioning')
    site.f.conf['assistant_wake_enabled'] = True
    monkeypatch.setattr(site.f, 'enqueue', lambda *a, **kw: None, raising=False)
    wake.wake_intent(A, 'dm-a'); wake.wake_intent(B, 'dm-b')
    sent = []
    worker = importlib.import_module('raven_chat_bridge.control')
    monkeypatch.setattr(worker.transport, 'wake_ping', lambda nonce: sent.append(nonce) or 'warming')
    worker.wake_pump(); worker.wake_pump()
    assert len(sent) == 1
    assert all(row['last_code'] == 'warming' for row in site.rows[site.storage.OUTBOX].values()
               if row['event_type'] == 'wake-intent')
    assert not any(row.get('record_kind') == 'permit' for row in site.rows.get(site.storage.INBOX, {}).values())


def test_open_assistant_enqueues_wake_after_native_provisioning(site, monkeypatch):
    entry = importlib.import_module('raven_chat_bridge.lms_entry')
    calls = []
    monkeypatch.setattr(entry, 'ensure_assistant', lambda: calls.append('native') or {'parent_channel_id': 'dm-a'})
    monkeypatch.setattr(entry, 'wake_intent', lambda owner, channel: calls.append((owner, channel)))
    assert entry.open_assistant() == {'parent_channel_id': 'dm-a'}
    assert calls == ['native', (A, 'dm-a')]


def test_cold_budget_is_explicit_bounded_and_replayed_unchanged(site):
    control = importlib.import_module('raven_chat_bridge.control')
    job = question_outbox(site)
    assert control.submit(job).job.cold_start_budget_ms == 0
    site.f.conf['assistant_cold_dispatch_enabled'] = True
    site.f.conf['assistant_cold_start_budget_ms'] = 600_001
    with pytest.raises(ValueError): control.cold_budget()
    site.f.conf['assistant_cold_start_budget_ms'] = 600_000
    assert control.submit(job).job.cold_start_budget_ms == 0  # no change on replay


def test_warming_is_sequenced_metadata_and_cannot_claim_ready(site, tmp_path):
    _, control, models, _, result, job = sealed(site, tmp_path)
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control.submit(job)
    wire = models.JobStatus(event_id='cold-warming', binding=result.binding, status='warming', sequence=1_000_012)
    assert control._status_event(models.JobStatus.model_validate_json(wire.model_dump_json()), job)
    event = site.realtime[-1][1]
    assert event['status'] == 'warming' and event['answer_id'] is None
    assert set(event) == {'job_id', 'channel_id', 'source_id', 'source_revision', 'sequence',
                          'status', 'card_id', 'answer_id', 'answer_mode'}
    before = len(site.realtime)
    assert control._status_event(wire, job)
    assert len(site.realtime) == before  # Poll replay is idempotent locally, too.
    with pytest.raises(ValueError):
        models.JobStatus(event_id='warming', binding=result.binding, status='warming')
    with pytest.raises(PermissionError): status.publish(result.binding, A, 'ready')
    generating = wire.model_copy(update={'event_id': 'cold-generating', 'status': 'generating', 'sequence': 1_000_024})
    assert control._status_event(generating, job)
    assert control._status_event(wire, job)  # Delayed warming cannot rewind generating.
    assert control._status_event(wire.model_copy(update={'sequence': 1_000_025}), job)
    assert site.realtime[-1][1]['status'] == 'generating'
    assert status.snapshot(A, result.binding.channel_id)[0]['status'] == 'generating'


def test_typing_trigger_reads_no_text_and_wake_protocol_mirrors_are_exact():
    root = Path(__file__).resolve().parents[2]
    js = (root / 'bridge/raven_chat_bridge/public/js/assistant.js').read_text()
    assert 'warming: "جارٍ تجهيز الخدمة"' in js and 'event.isTrusted' in js
    assert 'Date.now() - lastWake < 600000' in js
    source = (root / 'contracts/assistant_v2/wake_auth.py').read_text()
    for path in ['scr/gpu_modal/gateway/wake_auth.py']:
        assert (root / path).read_text() == source


def test_native_wake_signer_matches_gateway_protocol_without_inference_sdk(site):
    native = importlib.import_module('raven_chat_bridge.service_auth')
    ring = {'active_key_id': 'TEST-wake', 'keys': {'TEST-wake': base64.b64encode(secrets.token_bytes(32)).decode()}}
    assert native.wake_headers(ring, 'university.invalid', 1792551600, 'a' * 32) == headers(
        ring, 'university.invalid', 1792551600, 'a' * 32)
