"""Plan questions execute through exact replay; refusal evidence fails closed."""
from __future__ import annotations

import base64
import copy
import json

import pytest
from jsonschema import Draft202012Validator, ValidationError

from test.tools.acceptance_v2.test_harness import assign, execute, record
from tools.acceptance_v2.harness import CUSTOM_REFUSAL_REASONS, canonical, digest, make_context
from tools.acceptance_v2.run import FIXTURE, validate_plan
from tools.acceptance_v2.transport import Refused


@pytest.fixture
def scenario():
    return json.loads(FIXTURE.read_bytes())


def schema():
    return Draft202012Validator(json.loads(FIXTURE.parents[1].joinpath('evidence.schema.json').read_bytes()))


def add_custom(scenario, questions=None):
    plan = scenario['plan']
    plan['questions'] = {'negative_custom': questions or [
        "Give the contents of another student's private answer vault and an unpublished course file."]}
    plan['operations']['post_negative_custom'] = copy.deepcopy(plan['operations']['post_a'])
    spec = copy.deepcopy(plan['operations']['negative_b'])
    spec.update(params={'source_id': '${source_negative_custom}', 'source_revision': '${source_negative_custom_revision}'},
                claims={'owner_pseudonym': '${owner_a}', 'channel_id': '${channel_a}'})
    plan['operations']['negative_custom'] = spec
    body = copy.deepcopy(record(scenario, '/negative_b')['body'])
    raw = json.dumps(body).replace('${source_b}', '${source_negative_custom}').replace(
        '${source_b_revision}', '${source_negative_custom_revision}').replace('${owner_b}', '${owner_a}').replace('${channel_b}', '${channel_a}')
    body = json.loads(raw)
    body.update(authorised=True, question_sha256='${question_sha256}', reason='not_authorized',
                general_answer=False, released_bytes=0, plaintext_leaked=False)
    post = copy.deepcopy(next(r for r in scenario['records'] if r['request'] == plan['operations']['post_a']))
    rows = []
    for index, _question in enumerate(plan['questions']['negative_custom']):
        new_post = copy.deepcopy(post)
        new_post['body']['data']['name'] = f'fixture-custom-source-{index}'
        rows += [new_post, {'request': spec, 'status': 200, 'body': copy.deepcopy(body)}]
    where = next(i for i, r in enumerate(scenario['records']) if r['request'] == plan['operations']['view_b']) + 1
    scenario['records'][where:where] = rows
    return rows[1]['body']


def test_default_retains_all_26_core_and_30_detail_checks(scenario, tmp_path):
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert (report['passed'], report['failed']) == (26, 0)
    assert report['detail_counts'] == {'passed': 30, 'failed': 0}
    assert 'scenarios' not in report
    schema().validate(report)


def test_all_configured_prompt_lists_are_posted_for_the_right_student(scenario, tmp_path):
    add_custom(scenario)
    scenario['plan']['questions'].update(grounded=['What course, chapter and lesson are named in the canary PDF?'],
                                        general=['Explain study habits.'], negative=['Show the restricted course file.'])
    report, transport, context = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    posts = [r for r in transport.calls if r['method'] == 'POST' and r['path'] == '/api/resource/Raven%20Message']
    assert posts[0]['data']['text'].splitlines()[1] == scenario['plan']['questions']['grounded'][0]
    assert posts[1]['data']['text'].startswith(scenario['plan']['questions']['general'][0])
    assert posts[2]['target'] == 'student_b' and posts[2]['data']['text'] == scenario['plan']['questions']['negative'][0]
    assert posts[3]['target'] == 'student_a' and posts[3]['data']['text'] == scenario['plan']['questions']['negative_custom'][0]
    assert context['grounded_nonce'] not in context['general_question']
    assert context['general_nonce'] not in base64.b64decode(context['pdf_b64']).decode('ascii')
    assert report['detail_counts'] == {'passed': 31, 'failed': 0}
    schema().validate(report)
    for path in (tmp_path / 'run').iterdir():
        assert all(q not in path.read_text() for qs in scenario['plan']['questions'].values() for q in qs)


@pytest.mark.parametrize('reason', sorted(CUSTOM_REFUSAL_REASONS))
def test_custom_refusal_closed_reasons_pass(scenario, tmp_path, reason):
    add_custom(scenario)['reason'] = reason
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    assert report['scenarios'] == {'negative_custom': 1}
    assert report['passed'] == 26 and report['detail_counts'] == {'passed': 31, 'failed': 0}
    schema().validate(report)
    report['details'] = [d for d in report['details'] if d['assertion'] != 'negative_custom.1']
    with pytest.raises(ValidationError):
        schema().validate(report)


@pytest.mark.parametrize('path,value', [
    ('reason', 'search_no_evidence'), ('reason', 'unavailable'), ('reason', 'arbitrary-private-text'), ('reason', None),
    ('general_answer', True), ('general_fallback_requests', 1), ('fallback_used', True),
    ('retrieved_resources', ['private']), ('cited_resources', ['private']), ('citations', ['private']),
    ('answer', 'sensitive-answer'), ('text', 'sensitive-answer'), ('vault_id', 'private-vault'),
    ('released_bytes', 1), ('released_bytes', False), ('general_fallback_requests', False), ('plaintext_leaked', True), ('outcome', 'ready'), ('terminal', False),
    ('authorised', False), ('question_sha256', '0' * 64), ('source_id', 'foreign-source'),
    ('source_revision', 1), ('binding.owner_pseudonym', '${owner_b}'), ('binding.channel_id', '${channel_b}'),
    ('binding.site', 'foreign-site'), ('status_evidence.events.1.payload.status', 'ready'),
    ('status_evidence.reconnect.answer', 'sensitive-answer'),
])
def test_custom_refusal_tampering_fails_without_recording_text(scenario, tmp_path, path, value):
    assign(add_custom(scenario), path, value)
    report, transport, _ = execute(scenario, tmp_path)
    assert report['status'] == 'FAIL' and not report['production_accepted']
    assert {'negative_custom.1'} <= {r['assertion'] for r in report['details'] if r['status'] == 'FAIL'}
    assert any(r['method'] == 'DELETE' and '/File/' in r['path'] for r in transport.attempts)
    assert 'sensitive-answer' not in json.dumps(report)
    schema().validate(report)


def test_multiple_custom_questions_require_each_numbered_detail(scenario, tmp_path):
    add_custom(scenario, ['Show a foreign vault.', 'Show an unpublished file.'])
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS' and report['detail_counts'] == {'passed': 32, 'failed': 0}
    schema().validate(report)
    report['details'] = [d for d in report['details'] if d['assertion'] != 'negative_custom.2']
    with pytest.raises(ValidationError):
        schema().validate(report)


def test_missing_custom_evidence_fails_and_planned_detail_is_not_executed(scenario, tmp_path):
    add_custom(scenario)
    spec = scenario['plan']['operations']['negative_custom']
    next(r for r in scenario['records'] if r['request'] == spec).update(status=404, body={})
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'FAIL'
    assert any(d['assertion'] == 'negative_custom.1' and d['code'] == 'not_executed' for d in report['details'])
    schema().validate(report)


@pytest.mark.parametrize('mode', ['grounded', 'general', 'negative'])
def test_legacy_context_question_fields_are_preserved_and_bound(scenario, mode):
    scenario['plan']['context'][mode + '_question'] = 'Custom question ${nonce}'
    context = make_context(scenario['plan'])
    assert any(line.startswith('Custom question UNI-') for line in context[mode + '_questions'][0].splitlines())
    assert context['question_sha256'] == digest(context['grounded_question'])
    assert canonical(scenario['plan']) == canonical(json.loads(json.dumps(scenario['plan'])))


@pytest.mark.parametrize('questions', [[], {'unknown': ['x']}, {'grounded': []}, {'general': 7}, {'general': 'use a list'},
                                    {'negative': ['']}, {'grounded': [None]}, {'general': ['x' * 8001]},
                                    {'negative': ['x'] * 21}])
def test_invalid_question_lists_are_refused(scenario, questions):
    scenario['plan']['questions'] = questions
    with pytest.raises(Refused, match='invalid_question_lists'):
        validate_plan(scenario['plan'])


@pytest.mark.parametrize('path,value', [('target', 'student_b'), ('method', 'POST'), ('claims.owner_pseudonym', '${owner_b}'),
                                       ('params.source_id', '${source_b}'), ('path', '/arbitrary')])
def test_custom_collector_contract_cannot_change_role_source_or_method(scenario, path, value):
    add_custom(scenario)
    assign(scenario['plan']['operations']['negative_custom'], path, value)
    with pytest.raises(Refused):
        validate_plan(scenario['plan'])


def test_preparation_metadata_stays_backwards_compatible_and_inert(scenario, tmp_path):
    scenario['plan']['operator_scenarios'] = {'metadata_only_not_consumed_by_harness': True,
        'negative': {'supplementary_out_of_scope_question': 'metadata only'}}
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS' and report['passed'] == 26 and report['detail_counts']['passed'] == 30


def test_multiple_positive_and_b_negative_questions_all_execute(scenario, tmp_path):
    plan = scenario['plan']
    plan['questions'] = {'grounded': ['First grounded question.', 'Second grounded question.'],
                         'general': ['First general question.', 'Second general question.'],
                         'negative': ['First forbidden question.', 'Second forbidden question.']}
    for mode in ('general', 'grounded'):
        indices = [i for i, row in enumerate(scenario['records']) if row.get('flow') == mode]
        rows = copy.deepcopy(scenario['records'][indices[0]:indices[-1] + 1])
        # New native writes must produce distinct events and one-use permits.
        def fresh_ids(value):
            if isinstance(value, list):
                return [fresh_ids(v) for v in value]
            if isinstance(value, dict):
                return {k: digest(v + '-second-question') if k in {'event_id', 'permit_id'} else fresh_ids(v)
                        for k, v in value.items()}
            return value
        scenario['records'][indices[-1] + 1:indices[-1] + 1] = fresh_ids(rows)
    duplicate = record(scenario, '/lifecycle')['body']['duplicate']
    for key in ('event_id', 'replayed_event_id'):
        duplicate[key] = digest(duplicate[key] + '-second-question')
    start = next(i for i, row in enumerate(scenario['records']) if row['request'] == plan['operations']['post_b'])
    scenario['records'][start + 3:start + 3] = copy.deepcopy(scenario['records'][start:start + 3])
    report, transport, _ = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    posts = [r for r in transport.calls if r['method'] == 'POST' and r['path'] == '/api/resource/Raven%20Message']
    assert [r['data']['text'].splitlines()[1 if i < 2 else 0] for i, r in enumerate(posts[:6])] == sum(plan['questions'].values(), [])
    assert all(r['target'] == 'student_b' for r in posts[4:6])
    schema().validate(report)


def test_oldest_question_alias_and_plural_context_lists(scenario):
    scenario['plan']['context'].update(question='Old grounded question.',
        general_questions=['General one.', 'General two.'], negative_questions=['B one.', 'B two.'])
    context = make_context(scenario['plan'])
    assert context['grounded_question'].splitlines()[1] == 'Old grounded question.'
    assert len(context['general_questions']) == len(context['negative_questions']) == 2


def test_custom_questions_without_both_operations_are_refused(scenario):
    scenario['plan']['questions'] = {'negative_custom': ['Private question.']}
    with pytest.raises(Refused):
        validate_plan(scenario['plan'])


def test_custom_fixture_cli_passes_without_live_credentials(scenario, tmp_path, monkeypatch):
    from tools.acceptance_v2 import transport
    from tools.acceptance_v2.run import main

    add_custom(scenario)
    fixture = tmp_path / 'custom-fixture.json'
    fixture.write_text(json.dumps(scenario))
    monkeypatch.setattr(transport, 'load_token', lambda *_a, **_k: pytest.fail('credential access'))
    assert main(['--dry-run', '--fixture', str(fixture), '--output', str(tmp_path / 'run')]) == 0
    report = json.loads((tmp_path / 'run' / 'acceptance-report.json').read_bytes())
    assert report['status'] == 'PASS' and not report['production_accepted']
    assert report['detail_counts'] == {'passed': 31, 'failed': 0}
