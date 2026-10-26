"""Live-only deletion safety: capability, early intent and every acknowledgement."""
import copy
import json
import time
from types import SimpleNamespace

import pytest

from test.tools.acceptance_v2.test_harness import execute, failed
from test.tools.acceptance_v2.test_transport import Opener, Response
from tools.acceptance_v2 import transport
from tools.acceptance_v2.harness import Harness, Journal
from tools.acceptance_v2.run import FIXTURE
from tools.acceptance_v2.transport import Live, Refused, Reply, delete_capability, validate_delete_plan

CAP = {'schema': 'acceptance-v2-evidence', 'schema_version': 2, 'content_free': True, 'release_commit': 'a' * 40,
    'hooks': ['delete', 'purge'], 'operator_required': [], 'delete_completion': {'revision': 'delete-completion-v1',
    'route': '/v2/acceptance/native_delete', 'intent_route': '/v2/acceptance/cleanup_intent',
    'selectors': ['run_id', 'doctype', 'name'], 'resources': ['File', 'LMS Enrollment'], 'signed': True}}
CONTEXT = {'site': 'motc.albasarcamp.org', 'run_id': 'b' * 32, 'release_commit': 'a' * 40}


def native_plan():
    """Reviewed-plan migration in memory; shared historical fixture stays frozen."""
    plan = json.loads(FIXTURE.read_bytes())['plan']
    plan['context'].update(CONTEXT, cleanup_course_id='c' * 64)
    for group in ('canary', 'revoke', 'restore_enrollment', 'cleanup'):
        for action in plan[group]:
            request = action['request']
            parts = transport.unquote(request['path']).split('/')
            doctype = parts[3]
            if request['method'] == 'DELETE':
                action['delete_evidence'] = proof(doctype, parts[4], 'native_delete')
            elif request['method'] == 'POST' and doctype in {'File', 'LMS Enrollment'}:
                captures = [key for key, path in action['capture'].items() if path == 'data.name']
                action['cleanup_intent'] = proof(doctype, '${' + captures[0] + '}', 'cleanup_intent')
    return plan


def proof(doctype='File', name='temporary', kind='native_delete'):
    resource = {'site': '${site}', 'run_id': '${run_id}', 'doctype': doctype, 'name': name}
    claims = {'owner_pseudonym': '${owner_a}', 'channel_id': '${channel_a}'}
    if doctype == 'LMS Enrollment': resource.update(owner_pseudonym='${owner_a}', course_id='${cleanup_course_id}')
    return {'resource': resource, 'request': {'target': 'evidence', 'method': 'GET', 'path': '/v2/acceptance/' + kind,
        'params': {k: resource[k] for k in ('run_id', 'doctype', 'name')}, 'claims': claims}}


@pytest.mark.parametrize('change', ['absent', 'unsigned', 'wrong-release', 'pending-operator', 'numeric-signed', 'wrong-route'])
def test_missing_or_malformed_delete_capability_never_authorizes_transport(change, monkeypatch):
    cap = copy.deepcopy(CAP)
    if change == 'absent': cap.pop('delete_completion')
    elif change == 'unsigned': cap['content_free'] = False
    elif change == 'wrong-release': cap['release_commit'] = 'c' * 40
    elif change == 'pending-operator': cap['operator_required'] = ['delete']
    elif change == 'numeric-signed': cap['delete_completion']['signed'] = 1
    else: cap['delete_completion']['route'] = '/foreign'
    assert delete_capability(cap, CONTEXT) is False
    assert delete_capability(CAP, CONTEXT) is True
    live = Live({'admin': {'origin': 'https://native.invalid'}})
    live.clients['admin'] = SimpleNamespace(request_reply=lambda *_a, **_k: pytest.fail('mutation before signed capability'))
    for method in ('POST', 'PUT', 'DELETE'):
        with pytest.raises(Refused, match='delete_capability_required_before_mutation'):
            live.send({'target': 'admin', 'method': method, 'path': '/api/resource/File/temporary'}, CONTEXT)


def test_verified_capability_arms_exact_run_and_failed_refresh_disarms(monkeypatch):
    monkeypatch.setattr(transport.ServiceAuthSettings, 'from_keyring_file', lambda **_k: SimpleNamespace(signing_key=lambda **_kw: object()))
    monkeypatch.setattr(transport, 'sign_http_request', lambda *_a, **_kw: {})
    async def verify(*_a, **_kw): return SimpleNamespace(owner_user_id='owner-a', channel_id='channel-a')
    monkeypatch.setattr(transport, 'verify_http_request', verify)
    live = Live({'evidence': {'origin': 'https://audit.invalid', 'keyring_file': '/request', 'response_keyring_file': '/response',
        'purpose': 'evidence', 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a'}, 'admin': {'origin': 'https://native.invalid'}})
    live.opener = Opener(Response(json.dumps(CAP).encode()))
    live.clients['admin'] = SimpleNamespace(request_reply=lambda *_a, **_kw: Reply(204, {}))
    spec = {'target': 'evidence', 'method': 'GET', 'path': '/v2/bridge/evidence/capabilities'}
    live.send(spec, CONTEXT)
    delete = {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}
    assert live.send(delete, CONTEXT).status == 204
    with pytest.raises(Refused): live.send(delete, {**CONTEXT, 'run_id': 'd' * 32})
    live.opener.response.raw = b'{}'
    live.send(spec, CONTEXT)
    with pytest.raises(Refused): live.send(delete, CONTEXT)


@pytest.mark.parametrize('change', ['old-purge', 'foreign-resource', 'wrong-name', 'missing-creation-intent', 'cross-owner', 'unknown-doctype'])
def test_live_plan_refuses_bad_future_cleanup_before_any_mutation(change):
    plan = native_plan()
    validate_delete_plan(plan)
    action = next(a for a in plan['cleanup'] if a['request']['method'] == 'DELETE')
    spec = action['delete_evidence']
    if change == 'old-purge': spec['request']['path'] = '/v2/acceptance/purge'
    elif change == 'foreign-resource': spec['resource'] = {'resource_id': 'foreign'}
    elif change == 'wrong-name': spec['resource']['name'] = 'foreign'
    elif change == 'missing-creation-intent':
        next(a for a in plan['canary'] if a['request']['method'] == 'POST' and '/File' in a['request']['path']).pop('cleanup_intent')
    elif change == 'cross-owner':
        enrollment = next(a for a in plan['revoke'] if a['request']['method'] == 'DELETE')['delete_evidence']
        enrollment['request']['claims']['owner_pseudonym'] = 'foreign'
    else: spec['resource']['doctype'] = 'User'
    with pytest.raises(Refused): validate_delete_plan(plan)


def live_harness(replies):
    class Wire:
        calls = []
        def send(self, spec, context):
            self.calls.append(transport.expand(spec, context))
            return next(values)
    values = iter(replies)
    context = {**CONTEXT, 'started_ms': 1, 'negative_custom_questions': [], 'owner_a': 'owner-a', 'channel_a': 'channel-a'}
    instance = Harness({'owner_approval_sha256': 'f' * 64, 'operations': {}}, Wire(), SimpleNamespace(report={'mode': 'live'}),
        context, manifest_path=None, timeout=1, sleep=lambda _: None)
    instance.journal.probe_detail = lambda *_a, **_k: None
    instance.journal.ids = lambda *_a, **_k: None
    instance.delete_ready = True
    return instance


def intent():
    now = time.time_ns() // 1_000_000
    resource = {'site': CONTEXT['site'], 'run_id': CONTEXT['run_id'], 'doctype': 'File', 'name': 'temporary'}
    return {'resource': resource, 'intent_id': 'intent-a', 'intent_sha256': 'e' * 64, 'owner_approval_sha256': 'f' * 64,
        'started_at_ms': now - 1000, 'created_at_ms': now - 900, 'expires_at_ms': now + 60000}


@pytest.mark.parametrize('status', [200, 202, 204])
def test_every_live_delete_waits_for_intent_and_completion_even_synchronous_ack(status):
    start = intent(); now = time.time_ns() // 1_000_000
    complete = {**start, 'run_id': CONTEXT['run_id'], 'state': 'purged', 'tombstone_id': 't1', 'writer_receipt_id': 'w1',
        'native_absent': True, 'writer_fenced': True, 'producers_drained': True, 'readback_verified': True,
        'vector_count': 0, 'text_count': 0, 'vault_count': 0,
        'deleted_at_ms': now - 100, 'writer_cleanup_at_ms': now - 50, 'native_cleanup_at_ms': now}
    instance = live_harness([Reply(200, start), Reply(status, {'message': 'ok'}), Reply(200, complete)])
    action = {'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}, 'delete_evidence': proof()}
    instance.action(action); instance.action(action)
    assert [r['method'] for r in instance.transport.calls] == ['GET', 'DELETE', 'GET']
    assert instance.transport.calls[0]['path'] == '/v2/acceptance/cleanup_intent'


def test_invalid_intent_stops_delete_before_native_mutation():
    bad = {**intent(), 'intent_sha256': 'invalid'}
    instance = live_harness([Reply(200, bad)])
    with pytest.raises(Refused, match='cleanup_intent_mismatch'):
        instance.action({'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}, 'delete_evidence': proof()})
    assert len(instance.transport.calls) == 1 and instance.transport.calls[0]['method'] == 'GET'


def test_harness_rejects_missing_feature_before_touching_valid_live_plan(tmp_path, monkeypatch):
    scenario = json.loads(FIXTURE.read_bytes())
    scenario['plan'] = native_plan()
    # A historical fixture is intentionally not upgraded into live evidence.
    original = Journal.__init__
    def initialize(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.report['mode'] = 'live'
    monkeypatch.setattr(Journal, '__init__', initialize)
    report, wire, _ = execute(scenario, tmp_path)
    assert report['status'] == 'FAIL' and failed(report, 'evidence_hooks')
    assert not any(request['method'] != 'GET' for request in wire.attempts)


def completion(start):
    now = time.time_ns() // 1_000_000
    return {**start, 'run_id': CONTEXT['run_id'], 'state': 'purged', 'tombstone_id': 't1', 'writer_receipt_id': 'w1',
        'native_absent': True, 'writer_fenced': True, 'producers_drained': True, 'readback_verified': True,
        'vector_count': 0, 'text_count': 0, 'vault_count': 0,
        'deleted_at_ms': now - 100, 'writer_cleanup_at_ms': now - 50, 'native_cleanup_at_ms': now}


def private_journal(tmp_path):
    return Journal(tmp_path / 'run', mode='live', run_id=CONTEXT['run_id'], site=CONTEXT['site'],
        commit=CONTEXT['release_commit'], manifest_sha256='d' * 64, plan_sha256='e' * 64)


def test_failed_assertion_still_verifies_cleanup_with_fresh_deadline_and_then_restores(tmp_path):
    start = intent()
    done = completion(start)
    instance = live_harness([Reply(200, start), Reply(202, {'message': 'ok'}), Reply(202, {}), Reply(200, done), Reply(200, {})])
    instance.journal = private_journal(tmp_path)
    instance.context.update(file_id='temporary', resource={'synthetic': True})
    restore = {'target': 'admin', 'method': 'PUT', 'path': '/api/resource/File/original'}
    instance.plan['cleanup'] = [
        {'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}, 'delete_evidence': proof()},
        {'request': restore}]
    elapsed = [0]
    instance.clock = lambda: elapsed[0]
    instance.sleep = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
    instance.interval = 0.25
    def failed_flow():
        elapsed[0] = 1000  # Flow has already used far more than timeout=1.
        instance.require('student_a_view', {'synthetic_failure': False})
    instance.preflight = failed_flow
    instance.touched = True
    instance.transport.finish = lambda: None
    report = instance.run()
    assert failed(report, 'student_a_view') and not failed(report, 'tombstone_purge')
    assert instance.cleanup_verified and elapsed[0] == 1000.25
    assert [r['method'] for r in instance.transport.calls] == ['GET', 'DELETE', 'GET', 'GET', 'PUT']
    assert any(row['assertion'] == 'tombstone_purge' and row['http_status'] == 200
        and row['cause']['code'] == 'verified' for row in report['probe_details'])
    assert any(group.startswith('delete_completion.') for group in report['identifiers'])
    raw = (tmp_path / 'run' / 'evidence-journal.jsonl').read_text()
    assert all(value not in raw for value in ('temporary', 'original', 'owner-a', 'native_cleanup_at_ms'))


@pytest.mark.parametrize('status', [401, 403, 404, 409, 429, 500, 503])
def test_cleanup_http_rejection_is_journaled_without_response_body(tmp_path, status):
    replies = [Reply(200, intent()), Reply(status, {'private': 'remote-sensitive-body'})]
    if status == 500:
        replies.append(Reply(500, {'private': 'remote-sensitive-body'}))
    instance = live_harness(replies)
    instance.journal = private_journal(tmp_path)
    instance.plan['cleanup'] = [{'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'},
        'delete_evidence': proof()}]
    with pytest.raises(Refused, match='cleanup_actions_unverified'):
        instance.cleanup()
    report = instance.journal.finish()
    details = [row for row in report['probe_details'] if row['cause']['code'] == 'canary_action_failed']
    assert len(details) == (2 if status == 500 else 1)
    assert all(row['http_status'] == status for row in details)
    assert len(instance.transport.calls) == (3 if status == 500 else 2)
    assert not instance.delete_completions and not instance.cleanup_verified
    assert 'remote-sensitive-body' not in (tmp_path / 'run' / 'evidence-journal.jsonl').read_text()


def test_cleanup_delete_retries_one_500_then_requires_signed_completion(tmp_path):
    start = intent()
    instance = live_harness([Reply(200, start), Reply(500, {}), Reply(204, {}), Reply(200, completion(start))])
    instance.journal = private_journal(tmp_path)
    instance.context.update(file_id='temporary', resource={'synthetic': True})
    instance.plan['cleanup'] = [{'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'},
        'delete_evidence': proof()}]
    sleeps = []
    instance.sleep = sleeps.append
    instance.cleanup()
    report = instance.journal.finish()
    assert [request['method'] for request in instance.transport.calls] == ['GET', 'DELETE', 'DELETE', 'GET']
    assert sleeps == [2] and instance.cleanup_verified
    assert len([row for row in report['probe_details'] if row['cause']['code'] == 'canary_action_failed']) == 1
    entries = [json.loads(line) for line in (tmp_path / 'run' / 'evidence-journal.jsonl').read_text().splitlines()]
    assert any(row.get('type') == 'cleanup_retry' and row['http_status'] == 500 for row in entries)
