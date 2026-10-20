"""Security regression coverage for both modes and every release boundary."""
from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator

from test.tools.acceptance_v2.test_harness import assign, execute, failed, record
from tools.acceptance_v2.assertions import DETAILS, RELEASES
from tools.acceptance_v2.harness import REQUIRED_HOOKS
from tools.acceptance_v2.run import FIXTURE, validate_plan
from tools.acceptance_v2.transport import Refused


@pytest.fixture
def scenario():
    return json.loads(FIXTURE.read_bytes())


def detail_failed(report, name):
    return any(row['assertion'] == name and row['status'] == 'FAIL' for row in report['details'])


def test_v2_complete_report_has_both_flows_and_all_barriers(scenario, tmp_path):
    report, transport, context = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS' and report['schema_version'] == 2
    assert {row['assertion'] for row in report['details']} == set(DETAILS)
    assert report['detail_counts'] == {'passed': len(DETAILS), 'failed': 0}
    assert set(report['identifiers']) >= {'binding', 'general_binding', 'general_modal', 'error_log'}
    assert context['general_binding']['job_id'] != context['grounded_binding']['job_id']
    barriers = [c for c in transport.calls if c['path'].endswith('/revocation_barrier')]
    assert {(c['params']['answer_mode'], c['params']['stage']) for c in barriers} == {
        (mode, stage) for mode, stages in RELEASES.items() for stage in stages}
    assert len({c['params']['source_id'] for c in barriers}) == 9
    for path in (tmp_path / 'run').iterdir():
        raw = path.read_text()
        assert all(context[k] not in raw for k in ('general_nonce', 'grounded_nonce', 'grounded_question', 'general_question'))
    schema = json.loads(FIXTURE.parents[1].joinpath('evidence.schema.json').read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(report)


@pytest.mark.parametrize('mode', ['grounded', 'general'])
@pytest.mark.parametrize('path,value', [
    ('events.1.payload.sequence', 1), ('events.1.payload.sequence', True),
    ('events.1.payload.source_revision', 1), ('events.1.payload.channel_id', 'foreign'),
    ('events.1.payload.source_id', 'foreign'), ('events.1.payload.job_id', 'foreign'),
    ('events.1.payload.status', 'generating'), ('events.1.payload.text', 'PRIVATE-CANARY'),
    ('events.1.payload.answer', 'PRIVATE-CANARY'), ('events.1.payload.tokens', ['PRIVATE-CANARY']),
    ('events.1.cause', 'timer'), ('events.1.payload.answer_id', 'premature-vault'),
    ('events.3.committed_at_ms', 0), ('vault_committed_at_ms', 99999999999999),
    ('reconnect.sequence', 2), ('reconnect.answer', 'PRIVATE-CANARY'), ('events.3.payload.status', 'refused'),
])
def test_status_binding_monotonicity_real_causes_and_no_text(scenario, tmp_path, mode, path, value):
    assign(record(scenario, '/chain', mode=mode)['body']['status_evidence'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, mode + '.status') and report['status'] == 'FAIL'
    assert 'PRIVATE-CANARY' not in json.dumps(report)


@pytest.mark.parametrize('path,value,assertion', [
    ('retrieval.text_reads', 1, 'general.authorised_retrieval'),
    ('retrieval.rerank_requests', 1, 'general.authorised_retrieval'),
    ('retrieval.search_completed', False, 'general.authorised_retrieval'),
    ('retrieval.dependencies', [{'chunk_id': 'forbidden'}], 'general.authorised_retrieval'),
    ('manifest.no_evidence_reason', 'timeout', 'general.manifest'),
    ('manifest.no_evidence_reason', 'not_authorized', 'general.manifest'),
    ('manifest.dependencies.0.digest', '0' * 64, 'general.manifest'),
    ('manifest.dependencies.0.kind', 'history', 'general.manifest'),
    ('manifest.dependencies.0.version', 1, 'general.manifest'),
    ('manifest.dependencies.0.derived_from', ['untracked'], 'general.manifest'),
    ('manifest.pins.model_digest', '0' * 64, 'general.manifest'),
    ('manifest.pins.template_digest', '0' * 64, 'general.manifest'),
    ('result.citations', ['fabricated-source'], 'general.manifest'),
    ('result.answer_mode', 'grounded', 'general.manifest'),
    ('result.decision_policy_version', None, 'general.manifest'),
])
def test_general_has_question_only_no_text_rerank_and_sealed_mode(scenario, tmp_path, path, value, assertion):
    assign(record(scenario, '/chain', mode='general')['body'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, assertion) and not report['production_accepted']


@pytest.mark.parametrize('where,path,value', [
    ('card', 'warning', ''), ('card', 'warning', 'arbitrary-warning'),
    ('card', 'source_revision', 1), ('card', 'channel_id', 'foreign'),
    ('card', 'answer_mode', 'grounded'), ('card', 'answer', 'PRIVATE-CANARY'),
    ('view', 'warning', ''), ('view', 'answer_mode', 'grounded'),
    ('view', 'citations', ['fabricated']), ('view', 'answer', '${nonce} [1]'),
    ('view', 'answer', '${nonce} https://unapproved.invalid'), ('view', 'answer', '${nonce} Course: ${course_id}'),
])
def test_general_warning_is_present_on_actual_owner_card_and_view(scenario, tmp_path, where, path, value):
    operation = 'card_a' if where == 'card' else 'view_a'
    row = next(r for r in scenario['records'] if r.get('flow') == 'general' and r['request'] == scenario['plan']['operations'][operation])
    data = json.loads(row['body']['data']['text']) if where == 'card' else row['body']['message']
    assign(data, path, value)
    if where == 'card':
        row['body']['data']['text'] = json.dumps(data)
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'general.card' if where == 'card' else 'general.student_a_view')


@pytest.mark.parametrize('mode,stage', [(m, s) for m, stages in RELEASES.items() for s in stages])
@pytest.mark.parametrize('path,value', [('released_bytes_after_revoke', 1), ('general_fallback_requests', 1),
    ('decided_at_ms', 0), ('binding.source_revision', 1), ('hold_released', False)])
def test_revocation_is_proved_after_native_mutation_at_every_release(scenario, tmp_path, mode, stage, path, value):
    row = next(r for r in scenario['records'] if r['request']['path'].endswith('acceptance_revocation_state')
        and r['body']['stage'] == stage and r['body']['answer_mode'] == mode)
    assign(row['body'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, f'revoke.{mode}.{stage}')
    assert failed(report, 'revoked_a_view')


@pytest.mark.parametrize('path,value', [('duplicate.replayed_event_id', 'other-event'), ('duplicate.job_count', 2),
    ('duplicate.upstream_dispatches', 2), ('duplicate.card_count', 2), ('duplicate.receipt_count', 2),
    ('edit.binding.source_revision', 1), ('edit.previous_release', 'allow'), ('edit.stale_events_applied', 1),
    ('restart.instance_after', 'process-before'), ('restart.sequence_after', 1), ('restart.cursor_after', 0),
    ('restart.upstream_dispatches', 2), ('restart.receipt_count', 2), ('restart.reconnect.answer', 'PRIVATE-CANARY')])
def test_duplicate_edit_restart_preserve_binding_and_durable_state(scenario, tmp_path, path, value):
    assign(record(scenario, '/lifecycle')['body'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'lifecycle.' + path.split('.')[0])
    assert 'PRIVATE-CANARY' not in json.dumps(report)


@pytest.mark.parametrize('path,value', [('general_fallback_requests', 1), ('authorised', False), ('fault_restored', False),
    ('fallback_requests', 1), ('status_evidence.events.3.payload.status', 'ready')])
def test_modal_off_cannot_become_general_or_ready(scenario, tmp_path, path, value):
    assign(record(scenario, '/failure')['body'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, 'modal_unreachable')


@pytest.mark.parametrize('outcome', ['general', 'no-citation', 'ready'])
def test_authorization_denial_is_never_no_evidence(scenario, tmp_path, outcome):
    record(scenario, '/negative_b')['body']['outcome'] = outcome
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, 'student_b_retrieval')


@pytest.mark.parametrize('method,count', [('PRIVATE-CANARY', 2), ('Session Stopped', 1)])
def test_error_log_classifier_is_a_required_acceptance_gate(scenario, tmp_path, method, count):
    record(scenario, '/hygiene')['body']['error_log']['error_groups'] = [{'method': method, 'n': count}]
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'error_log') and failed(report, 'no_plaintext')
    assert 'PRIVATE-CANARY' not in (tmp_path / 'run' / 'summary-ar.txt').read_text()


@pytest.mark.parametrize('token', ['${grounded_nonce}', '${general_nonce}', '${user_a}', '${user_b}'])
def test_hygiene_scans_both_flows_and_identity_canaries(scenario, tmp_path, token):
    record(scenario, '/hygiene')['body']['samples'][0]['content'] = token
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, 'no_plaintext')


@pytest.mark.parametrize('hook', REQUIRED_HOOKS)
def test_each_required_capability_fails_preflight_before_canary(scenario, tmp_path, hook):
    record(scenario, '/capabilities')['body']['hooks'].remove(hook)
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, 'evidence_hooks')
    assert all(c['method'] == 'GET' for c in transport.attempts)


@pytest.mark.parametrize('version', [None, True, 1, 2.0, '2'])
def test_capability_schema_must_be_integer_v2(scenario, tmp_path, version):
    record(scenario, '/capabilities')['body']['schema_version'] = version
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, 'evidence_hooks')
    assert all(c['method'] == 'GET' for c in transport.attempts)


def test_legacy_plan_and_unsafe_native_edit_are_refused(scenario):
    plan = copy.deepcopy(scenario['plan'])
    del plan['schema_version']
    with pytest.raises(Refused):
        validate_plan(plan)
    plan = copy.deepcopy(scenario['plan'])
    plan['operations']['edit_a']['target'] = 'admin'
    with pytest.raises(Refused):
        validate_plan(plan)


def test_known_empty_course_uses_explicit_general_variant(scenario, tmp_path):
    chain = record(scenario, '/chain', mode='general')['body']
    chain['manifest']['no_evidence_reason'] = 'course_no_resources'
    chain['result']['no_evidence_reason'] = 'course_no_resources'
    record(scenario, 'commissioning.acceptance_chain', mode='general')['body']['sealed_result']['no_evidence_reason'] = 'course_no_resources'
    chain['retrieval'].update(tuple_filter=[], search_completed=False, catalog_complete=True, course_authorized=True)
    chain['status_evidence']['events'][1]['cause'] = 'catalog-check'
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'PASS'


@pytest.mark.parametrize('operation,assertion', [('/negative_b', 'negative.status'), ('/failure', 'failure.status')])
@pytest.mark.parametrize('field', ['site', 'owner_pseudonym', 'channel_id', 'source_id'])
def test_terminal_status_cannot_reuse_another_binding(scenario, tmp_path, operation, assertion, field):
    record(scenario, operation)['body']['binding'][field] = 'foreign-binding'
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, assertion)


@pytest.mark.parametrize('mode', ['grounded', 'general'])
def test_ready_cannot_follow_a_refused_or_duplicate_event(scenario, tmp_path, mode):
    status = record(scenario, '/chain', mode=mode)['body']['status_evidence']
    status['events'].insert(2, copy.deepcopy(status['events'][1]))
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, mode + '.status')


def test_report_schema_rejects_fixture_production_claim(scenario, tmp_path):
    report, _, _ = execute(scenario, tmp_path)
    report['production_accepted'] = True
    schema = json.loads(FIXTURE.parents[1].joinpath('evidence.schema.json').read_bytes())
    assert not Draft202012Validator(schema).is_valid(report)


@pytest.mark.parametrize('backend,native', [('failed', 'refused'), ('deferred', 'deferred')])
def test_modal_failure_keeps_the_observed_native_failure_state(scenario, tmp_path, backend, native):
    failure = record(scenario, '/failure')['body']
    failure.update(status=backend, native_status=native)
    failure['status_evidence']['events'][-1]['payload']['status'] = native
    failure['status_evidence']['events'][-1]['cause'] = 'native-refusal' if native == 'refused' else 'upstream-unavailable'
    failure['status_evidence']['reconnect']['status'] = native
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'PASS'


def test_duplicate_json_key_cannot_hide_plaintext_in_native_card(scenario, tmp_path):
    row = next(r for r in scenario['records'] if r.get('flow') == 'general' and r['request'] == scenario['plan']['operations']['card_a'])
    text = row['body']['data']['text']
    row['body']['data']['text'] = '{"warning":"PRIVATE-CANARY",' + text[1:]
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'general.card') and 'PRIVATE-CANARY' not in json.dumps(report)


def test_permits_are_single_use_across_both_positive_flows(scenario, tmp_path):
    chain = record(scenario, '/chain', mode='general')['body']
    chain['checkpoints'][0]['permit_id'] = record(scenario, '/chain')['body']['checkpoints'][0]['permit_id']
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'general.fresh_checkpoints')


def test_two_native_sources_cannot_claim_the_same_outbox_event(scenario, tmp_path):
    chain = record(scenario, '/chain', mode='general')['body']
    native = record(scenario, 'commissioning.acceptance_chain', mode='general')['body']
    event = record(scenario, '/chain')['body']['control']['event_id']
    chain['control']['event_id'] = native['outbox']['event_id'] = event
    report, _, _ = execute(scenario, tmp_path)
    assert detail_failed(report, 'general.chain_binding')
