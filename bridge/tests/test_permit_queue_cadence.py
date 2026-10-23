# ruff: noqa: F811
"""Native grants retain live policy reads while covering durable queue latency."""
import importlib
import json

import pytest

from bridge.tests.test_v2_runtime import question_outbox
from bridge.tests.v2_double import site as site  # noqa: F401


def native_checkpoint(site, *, stage='scope', ttl=65_000):
    control = importlib.import_module('raven_chat_bridge.control')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    row = question_outbox(site)
    control.submit(row)
    binding = control.binding_for(row)
    resource = site.policy.resources(row['native_owner'], 'C')[0][0]
    deps = [models.PromptDependency(dependency_id=resource.resource_id, kind='chunk', resource=resource,
        version=resource.resource_version, digest=rules.sha256(rules.canonical_json(resource.model_dump(mode='json'))))]
    digest = rules.sha256(rules.canonical_json({'binding': binding.model_dump(mode='json'), 'stage': stage,
        'policy_version': '1', 'dependencies': [d.model_dump(mode='json') for d in deps]}))
    now = site.storage.now_ms()
    cp = models.CheckpointRequest(event_id='event-a', checkpoint_id='check-a', binding=binding, stage=stage,
        dependency_hash=digest, dependencies=deps, requested_at_ms=now, deadline_ms=now + ttl)
    return control, cp


@pytest.mark.parametrize('stage', ['scope', 'text-rerank'])
def test_native_runner_grant_has_declared_thirty_second_window(site, stage):
    control, cp = native_checkpoint(site, stage=stage)
    answer = control.decision(cp)
    assert answer.outcome == 'allow'
    assert answer.permit.start_before_ms - answer.permit.issued_at_ms == 30_000


@pytest.mark.parametrize('remaining', [500, 5_000, 25_000])
def test_native_grant_clamps_to_checkpoint_deadline(site, remaining):
    control, cp = native_checkpoint(site, ttl=remaining)
    answer = control.decision(cp)
    assert answer.outcome == 'allow'
    assert answer.permit.start_before_ms == cp.deadline_ms


def test_authorization_still_runs_after_expiry_and_revocation_refuses_new_grant(site, monkeypatch):
    control, cp = native_checkpoint(site)
    first = control.decision(cp).permit
    monkeypatch.setattr(site.storage, 'now_ms', lambda: first.start_before_ms + 1)
    refreshed = cp.model_copy(update={'checkpoint_id': 'check-b', 'event_id': 'event-b',
        'requested_at_ms': first.start_before_ms + 1, 'deadline_ms': first.start_before_ms + 65_000})
    second = control.decision(refreshed).permit
    assert second.permit_id != first.permit_id
    assert second.checkpoint_id != first.checkpoint_id
    site.state['locked'] = {'L1'}
    with pytest.raises(PermissionError):
        control.decision(refreshed.model_copy(update={'checkpoint_id': 'check-c'}))


def test_authorization_work_crossing_deadline_returns_expired_and_never_mints(site, monkeypatch):
    control, cp = native_checkpoint(site)
    original = site.policy.authorize

    def slow_authorization(*a, **kw):
        original(*a, **kw)
        monkeypatch.setattr(site.storage, 'now_ms', lambda: cp.deadline_ms)

    monkeypatch.setattr(site.policy, 'authorize', slow_authorization)
    answer = control.decision(cp)
    assert answer.outcome == 'deny' and answer.code == 'permit_expired' and answer.permit is None
    assert not [row for row in site.rows.get(site.storage.INBOX, {}).values() if row.get('record_kind') == 'permit']


def test_native_deadline_respects_only_the_explicitly_approved_cold_budget(site):
    control, cp = native_checkpoint(site)
    row = next(row for row in site.rows[site.storage.OUTBOX].values() if row['event_type'] == 'submit')
    payload = json.loads(row['payload_json'])
    metadata = payload['submit_metadata']['job']
    metadata['deadline_ms'] = site.storage.now_ms() - 500
    metadata['cold_start_budget_ms'] = 30_000
    row['payload_json'] = json.dumps(payload)
    answer = control.decision(cp)
    assert answer.outcome == 'allow'
    assert answer.permit.start_before_ms == metadata['deadline_ms'] + metadata['cold_start_budget_ms']
    metadata['cold_start_budget_ms'] = 0
    row['payload_json'] = json.dumps(payload)
    answer = control.decision(cp)
    assert answer.outcome == 'deny' and answer.code == 'permit_expired'
