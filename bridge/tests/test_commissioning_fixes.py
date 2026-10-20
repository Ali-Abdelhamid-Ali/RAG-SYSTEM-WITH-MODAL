# ruff: noqa: F811 -- imported pytest fixture
"""Commissioning regressions: independent switches, fresh gates, installed signer."""
import importlib
import json
import secrets
import sys
from pathlib import Path

import pytest

from bridge.tests.test_v2_files import catalog
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import site as site


def fresh(site):
    site.f.conf.pop('assistant_authorization_mode', None)
    site.f.conf['assistant_policy_lock_coverage'] = False


def test_default_fresh_reads_allows_selection_without_coverage(site):
    fresh(site)
    config = importlib.import_module('raven_chat_bridge.config')
    actions = importlib.import_module('raven_chat_bridge.library_actions')
    assert config.authorization_mode() == 'fresh_reads'
    assert actions.save_library_selection('dm-a', 'C')['course_id'] == 'C'
    assert any(t[0] == 'get_value' and t[1] == 'LMS Enrollment' and t[3] == {'for_update': True, 'cache': False} for t in site.trace)
    assert {t[1] for t in site.trace if t[0] == 'get_values' and t[2] == {'for_update': True, 'cache': False}} == {
        'Course Lesson', 'Lesson Reference', 'Chapter Reference', 'File'}
    assert not any(t[0] == 'sql' and 'LOCK IN SHARE MODE' in t[1] for t in site.trace)


@pytest.mark.parametrize('mode,coverage,allowed', [('fresh_reads', False, True), ('fresh_reads', True, True),
    ('policy_locks', False, False), ('policy_locks', True, True)])
def test_modes_keep_coverage_attestation_exclusive_to_policy_locks(site, mode, coverage, allowed):
    site.f.conf.update(assistant_authorization_mode=mode, assistant_policy_lock_coverage=coverage)
    control = importlib.import_module('raven_chat_bridge.control')
    row = question_outbox(site)
    if allowed:
        assert control.submit(row).job.scope.allowed
    else:
        with pytest.raises(PermissionError):
            control.submit(row)


def test_unknown_mode_cannot_grant(site):
    site.f.conf['assistant_authorization_mode'] = 'unsafe'
    with pytest.raises(ValueError):
        with site.policy.gate():
            pytest.fail('unknown mode granted')


@pytest.mark.parametrize('change', ['enrollment', 'publication', 'lesson_gate', 'placement'])
@pytest.mark.parametrize('stage', ['scope', 'text-rerank', 'generation'])
def test_fresh_gate_refuses_revocation_after_submission(site, change, stage):
    fresh(site)
    control = importlib.import_module('raven_chat_bridge.control')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    event = control.submit(question_outbox(site))
    resource = event.job.scope.allowed[0]
    dependency = models.PromptDependency(dependency_id=resource.resource_id, kind='chunk', version=resource.resource_version,
        resource=resource, digest=rules.sha256(rules.canonical_json(resource.model_dump(mode='json'))))
    deps = [dependency]
    if stage == 'generation':
        deps.append(models.PromptDependency(dependency_id=event.job.binding.source_id, kind='question',
            version=event.job.binding.source_revision, digest=event.job.question_digest))
    digest = rules.sha256(rules.canonical_json({'binding': event.job.binding.model_dump(mode='json'), 'stage': stage,
        'policy_version': '1', 'dependencies': [d.model_dump(mode='json') for d in sorted(deps, key=lambda d: d.dependency_id)]}))
    checkpoint = models.CheckpointRequest(event_id='event-' + stage, checkpoint_id='check-' + stage, binding=event.job.binding,
        stage=stage, dependency_hash=digest, dependencies=deps, requested_at_ms=site.storage.now_ms(), deadline_ms=site.storage.now_ms() + 10000)
    assert control.decision(checkpoint).outcome == 'allow'
    if change == 'enrollment':
        site.rows['LMS Enrollment'].clear()  # raw mutation: deliberately no policy hook
    elif change == 'publication':
        site.rows['LMS Course']['C']['published'] = 0
    elif change == 'lesson_gate':
        site.state['locked'] = {'L1'}
    else:
        site.rows['Lesson Reference']['LR']['idx'] += 1
    site.f.db.commit()
    with pytest.raises(PermissionError):
        control.decision(checkpoint.model_copy(update={'checkpoint_id': 'new-checkpoint'}))


@pytest.mark.parametrize('phase', ['delivery', 'view'])
def test_fresh_delivery_and_view_refuse_raw_enrollment_revocation(site, tmp_path, phase):
    fresh(site)
    vault, _, _, _, result, job = sealed(site, tmp_path)
    if phase == 'view':
        vault.store_result(result, job)
    site.rows['LMS Enrollment'].clear()
    site.f.db.commit()
    if phase == 'delivery':
        vault.store_result(result, job)
        assert not site.rows.get(site.storage.VAULT)
        assert any(r.get('outcome') == 'refused' for r in site.rows[site.storage.INBOX].values())
    else:
        with pytest.raises(PermissionError):
            vault.view_answer(next(iter(site.rows[site.storage.VAULT])))


@pytest.mark.parametrize('wire_code', ['generation_disabled', 'unavailable'])
def test_generation_off_pushes_outbox_and_signed_terminal_card_once(site, monkeypatch, caplog, wire_code):
    fresh(site)
    site.f.conf.update(assistant_generation_enabled=False, assistant_library_push_enabled=True)
    row = question_outbox(site)
    assert 'question a' not in row['payload_json']
    site.f.db.commit()
    control = importlib.import_module('raven_chat_bridge.control')
    transport = importlib.import_module('raven_chat_bridge.transport')
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    core = auth._core()
    keys = {p: core.ServiceKey(key_id='test-' + p, purpose=core.ServicePurpose(p), site=site.f.local.site,
        secret=secrets.token_bytes(32), status='active') for p in ('jobs', 'result-write')}
    monkeypatch.setattr(auth, 'settings', lambda purpose: core.ServiceAuthSettings(mode='signed', environment='production',
        authority='rag.invalid', keys=(keys[purpose],), replay_redis_url='redis://unused.invalid/0'))
    binding = control.binding_for(row)
    terminal = models.JobStatus(event_id='disabled-event', binding=binding, status='failed', code='unavailable')
    pushed = []
    def http(method, url, **kwargs):
        assert url == 'https://rag.invalid/v2/bridge/control'
        assert site.trace[-1] == ('close',)
        request = models.ControlRequest.model_validate_json(kwargs['data'])
        pushed.extend(request.events)
        response = models.ControlResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce=request.poll_nonce,
            request_digest=rules.sha256(kwargs['data']), cursor='disabled-cursor', events=[terminal], more=False,
            acks=[models.EventAck(event_id=e.event_id, idempotency_key=e.idempotency_key, outcome='accepted') for e in request.events])
        payload = response.model_dump(mode='json')
        payload['events'][0]['code'] = wire_code
        body = json.dumps(payload).encode()
        headers = core.sign_http_request(core.ServiceAuthRequest(method=method, scheme='https', authority='rag.invalid',
            path='/v2/bridge/control', query='', body=body, headers={}), key=keys['result-write'],
            owner_user_id=binding.owner_pseudonym, channel_id=binding.channel_id, nonce=secrets.token_urlsafe(24))
        class Response:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def iter_content(self, **kwargs): yield body  # noqa: ARG002
        result = Response()
        result.headers = headers
        return result
    monkeypatch.setattr(transport.requests, 'request', http)
    control.tick()
    assert {t[2]['queue'] for t in site.trace if t[0] == 'enqueue'} == {'ai_chat', 'assistant_files'}
    control._send(binding.owner_pseudonym, binding.channel_id, 'jobs', 'leader')
    control._send(binding.owner_pseudonym, binding.channel_id, 'jobs', 'leader')
    assert len(pushed) == 1 and pushed[0].type == 'submit'
    assert site.rows[site.storage.OUTBOX][row['name']]['state'] == 'complete'
    cards = [r for r in site.rows['Raven Message'].values() if r.get('is_bot_message')]
    assert len(cards) == 1
    card = json.loads(cards[0]['text'])
    assert card['type'] == 'assistant_question_reference' and card['status'] == 'refused'
    assert card['job_id'] == binding.job_id and card['channel_id'] == binding.channel_id
    assert card['source_revision'] == binding.source_revision and card['answer_id'] is None
    assert not site.rows.get(site.storage.VAULT)
    assert 'question a' not in json.dumps(site.rows.get(site.storage.INBOX, {}), default=str) + caplog.text
    assert 'question a' not in json.dumps(site.rows[site.storage.OUTBOX], default=str)


def test_generation_does_not_control_view_or_library_kill_switches(site):
    config = importlib.import_module('raven_chat_bridge.config')
    site.f.conf.update(assistant_generation_enabled=False, assistant_library_push_enabled=False, assistant_view_enabled=False)
    assert config.dispatch_enabled() and not config.files_enabled()
    site.f.conf['assistant_library_push_enabled'] = True
    assert config.files_enabled() and not config.enabled('assistant_view_enabled')
    site.f.conf['raven_chat_bridge_enabled'] = False
    assert not config.dispatch_enabled() and not config.files_enabled()


def test_generation_switch_only_refuses_generation_permit(site, tmp_path):
    fresh(site)
    _, control, models, rules, result, _ = sealed(site, tmp_path)
    site.f.conf['assistant_generation_enabled'] = False
    deps = [result.manifest.dependencies[1]]
    for stage in ('text-rerank', 'generation'):
        current = deps if stage == 'text-rerank' else result.manifest.dependencies
        digest = (rules.sha256(rules.canonical_json({'binding': result.binding.model_dump(mode='json'), 'stage': stage,
            'policy_version': '1', 'dependencies': [d.model_dump(mode='json') for d in current]}))
            if stage == 'text-rerank' else result.dependency_hash)
        checkpoint = models.CheckpointRequest(event_id='disabled-' + stage, checkpoint_id='disabled-' + stage,
            binding=result.binding, stage=stage, dependency_hash=digest, dependencies=current,
            requested_at_ms=site.storage.now_ms(), deadline_ms=site.storage.now_ms() + 10000)
        decision = control.decision(checkpoint)
        assert decision.outcome == ('allow' if stage == 'text-rerank' else 'deny')
        if stage == 'generation':
            assert decision.permit is None and decision.code == 'unavailable'


def test_generation_stop_does_not_drop_already_permitted_delivery_or_view(site, tmp_path):
    fresh(site)
    vault, _, _, _, result, job = sealed(site, tmp_path)
    site.f.conf['assistant_generation_enabled'] = False
    vault.store_result(result, job)
    site.f.db.commit()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    assert vault.view_answer(vault_id).get_json()['message']['answer'].startswith('ANSWER CANARY')


def test_control_rechecks_fence_after_each_committed_status(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    transport = importlib.import_module('raven_chat_bridge.transport')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    row = question_outbox(site)
    binding = control.binding_for(row)
    response = models.ControlResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce='synthetic-poll-0001',
        request_digest='a' * 64, cursor='next-cursor', acks=[], more=False,
        events=[models.JobStatus(event_id=event, binding=binding, status='accepted') for event in ('status-1', 'status-2')])
    monkeypatch.setattr(transport, 'exchange', lambda **_kwargs: response)
    original_commit = site.f.db.commit
    def commit():
        original_commit()
        if site.storage.identity('status', 'status-1') in site.rows.get(site.storage.INBOX, {}):
            for item in site.rows[site.storage.INBOX].values():
                if item['record_kind'] == 'control-state':
                    item['fence'] += 1
    monkeypatch.setattr(site.f.db, 'commit', commit)
    with pytest.raises(ValueError, match='stale_revision'):
        control._send(binding.owner_pseudonym, binding.channel_id, 'jobs', 'leader')
    assert site.storage.identity('status', 'status-1') in site.rows[site.storage.INBOX]
    assert site.storage.identity('status', 'status-2') not in site.rows[site.storage.INBOX]


def test_selfcheck_vector_is_exact_frozen_contract_copy():
    root = Path(__file__).resolve().parents[2]
    source = json.loads((root / 'contracts/assistant_v2/vectors/hmac.json').read_text())
    bundled = json.loads((root / 'bridge/raven_chat_bridge/signing_vector.json').read_text())
    assert bundled['test_key_hex'] == source['test_key_hex']
    assert bundled['vector'] == source['vectors'][1]


def test_installed_signer_selfcheck_exercises_vector_and_tamper_without_native_io(site, monkeypatch):
    module = importlib.import_module('raven_chat_bridge.commissioning')
    monkeypatch.setattr(module.importlib.metadata, 'version', lambda name: {'raven-service-auth': '0.2.1',
        'http-message-signatures': '2.0.1', 'http-sfv': '0.9.9'}[name])
    assert module.selfcheck() == {'ok': True, 'code': 'ok', 'versions': {'raven-service-auth': '0.2.1',
        'http-message-signatures': '2.0.1', 'http-sfv': '0.9.9'}, 'canonical_vector': True}
    assert not site.trace


def test_selfcheck_uses_actual_vendored_021_wheel_without_installing(site, monkeypatch):
    wheel = next((Path(__file__).resolve().parents[1] / 'vendor').glob('raven_service_auth-0.2.1-*.whl'))
    monkeypatch.syspath_prepend(str(wheel))
    for name in tuple(sys.modules):
        if name == 'raven_service_auth' or name.startswith('raven_service_auth.'):
            monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module('raven_chat_bridge.commissioning')
    result = module.selfcheck()
    assert result['ok'] is True and result['canonical_vector'] is True
    assert result['versions']['raven-service-auth'] == '0.2.1'
    assert result['versions']['http-message-signatures'] == '2.0.1'
    assert not site.trace


def test_incompatible_signer_version_fails_even_if_vector_passes(site, monkeypatch):
    module = importlib.import_module('raven_chat_bridge.commissioning')
    monkeypatch.setattr(module.importlib.metadata, 'version', lambda name: '2.1.0' if name == 'http-message-signatures' else '0.2.1')
    result = module.selfcheck()
    assert result['ok'] is False and result['code'] == 'signer_version_mismatch'
    assert not site.trace


def test_status_compatibility_cannot_admit_arbitrary_codes_or_nonterminal_disabled(site):
    transport = importlib.import_module('raven_chat_bridge.transport')
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    payload = {'contract': 'assistant-v2', 'site': site.f.local.site, 'poll_nonce': 'synthetic-poll-0001',
        'request_digest': 'a' * 64, 'cursor': None, 'acks': [], 'more': False,
        'events': [{'type': 'status', 'event_id': 'status-1', 'binding': binding.model_dump(mode='json'), 'status': 'failed', 'code': 'private-canary'}]}
    with pytest.raises(ValueError):
        transport._control_response(json.dumps(payload).encode())
    payload['events'][0].update(code='generation_disabled', status='generated')
    with pytest.raises(ValueError):
        transport._control_response(json.dumps(payload).encode())


def test_fresh_files_reconcile_without_policy_coverage(site, monkeypatch, tmp_path):
    fresh(site)
    site.f.conf.update(assistant_generation_enabled=False, assistant_library_push_enabled=True)
    _, event, row = catalog(site, monkeypatch, tmp_path)
    assert event.type == 'catalog' and row['state'] == 'pending'
    site.rows['LMS Course'].clear()
    assert site.policy.resources(None, 'C') == []


def test_signer_import_failure_is_visible_in_linkage_status_without_exception_text(site, monkeypatch):
    module = importlib.import_module('raven_chat_bridge.commissioning')
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    def broken():
        raise ImportError('SECRET dependency failure')
    monkeypatch.setattr(auth, '_core', broken)
    site.f.session.user = 'operator'
    site.f.get_hooks = lambda _key, default: default
    payload = module.linkage_status().get_json()['message']
    assert payload['signer_selfcheck']['ok'] is False
    assert payload['signer_selfcheck']['code'] == 'signer_unavailable'
    assert 'SECRET' not in json.dumps(payload)
