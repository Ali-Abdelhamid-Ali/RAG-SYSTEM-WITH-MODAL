"""Grounded view acceptance uses the nonce and sealed citations, never opaque IDs."""
from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from test.tools.acceptance_v2.test_harness import assign, execute, failed, record
from tools.acceptance_v2.harness import canonical, digest, make_context, make_nonce
from tools.acceptance_v2.run import FIXTURE


@pytest.fixture
def scenario():
    return json.loads(FIXTURE.read_bytes())


def grounded_answer(scenario):
    return next(row['body']['message'] for row in scenario['records']
        if row.get('flow') == 'grounded' and row['request'] == scenario['plan']['operations']['view_a'])


def clauses(report, name):
    return next(row['clauses'] for row in report['assertion_details'] if row['assertion'] == name)


@pytest.mark.parametrize('attribution', ['model-asserted', 'evidence-derived'])
@pytest.mark.parametrize('marker', ['[S1]', '(S1)', 'S1:', '«S1»', 'S1'])
def test_grounded_view_passes_without_literal_ids(scenario, tmp_path, attribution, marker):
    answer = grounded_answer(scenario)
    answer['answer'] = '${nonce} ' + marker
    answer['citations'][0]['attribution'] = attribution
    report, _, context = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    assert all(clauses(report, 'student_a_view').values())
    assert clauses(report, 'grounded.identity') == {'course': False, 'chapter': False, 'lesson': False}
    assert all(context[key] not in answer['answer'] for key in ('course_id', 'chapter_id', 'lesson_id'))
    assert (report['passed'], report['failed'], report['detail_counts']) == (26, 0, {'passed': 30, 'failed': 0})


@pytest.mark.parametrize('path,value,clause', [
    ('vault_id', 'foreign-vault', 'vault_id'),
    ('status', 'pending', 'status_ready'),
    ('answer_mode', 'general', 'grounded_mode'),
    ('answer', 'No nonce here [S1]', 'nonce_in_text'),
    ('answer', None, 'text_is_string'),
    ('answer', '${nonce}', 'label_marker_in_text'),
    ('answer', '${nonce} [S10] XS1 S1_suffix', 'label_marker_in_text'),
    ('citations', [], 'citations_present'),
    ('citations', None, 'citations_present'),
    ('citations', {'label': 'S1'}, 'citations_present'),
    ('citations', ['S1'], 'citation_labels_valid'),
    ('citations.0.label', '', 'citation_labels_valid'),
    ('citations.0.label', 'source-text', 'citation_labels_valid'),
    ('citations.0.dependency_id', '', 'citation_labels_valid'),
    ('citations.0.dependency_id', None, 'citation_labels_valid'),
    ('citations.0.attribution', 'untrusted', 'citation_labels_valid'),
    ('citations.0.attribution', [], 'citation_labels_valid'),
])
def test_grounded_view_failed_clause_is_journaled(scenario, tmp_path, path, value, clause):
    assign(grounded_answer(scenario), path, value)
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, 'student_a_view')
    assert clauses(report, 'student_a_view')[clause] is False
    assert any(call['method'] == 'DELETE' for call in transport.attempts)
    events = [json.loads(line) for line in (tmp_path / 'run' / 'evidence-journal.jsonl').read_text().splitlines()]
    assert [e for e in events if e.get('type') == 'assertion_detail'] == report['assertion_details']


def test_every_citation_must_be_valid(scenario, tmp_path):
    answer = grounded_answer(scenario)
    answer['citations'].append({'label': 'S2', 'attribution': 'model-asserted'})
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, 'student_a_view')
    assert clauses(report, 'student_a_view')['citation_labels_valid'] is False


def test_identity_is_normalized_and_nonblocking(scenario, tmp_path):
    scenario['plan']['context'].update(course_id='assistant-canary', chapter_id='1815 Assistant Canary Chapter',
        lesson_id='1816 Assistant Canary Lesson')
    grounded_answer(scenario)['answer'] = '${nonce} ASSISTANT_CANARY, assistant-canary CHAPTER [S1]'
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    assert clauses(report, 'grounded.identity') == {'course': True, 'chapter': True, 'lesson': False}


@pytest.mark.parametrize('path,value,clause', [
    ('gateway.processor', 'foreign-processor', 'processor'),
    ('control.payload_digest', '0' * 64, 'control_digest'),
    ('retrieval.dependencies', [], 'dependencies_present'),
])
def test_other_require_sites_report_named_failures(scenario, tmp_path, path, value, clause):
    assign(record(scenario, '/chain')['body'], path, value)
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'FAIL'
    assert any(row['clauses'].get(clause) is False for row in report['assertion_details'])


def test_revocation_barrier_reports_the_failed_hold(scenario, tmp_path):
    next(row for row in scenario['records'] if row['request']['path'].endswith('/revocation_barrier'))['body']['held_before_release'] = False
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, 'revocation_barrier')
    assert clauses(report, 'revocation_barrier')['held_before_release'] is False


def test_clause_report_schema_is_optional_and_content_free(scenario, tmp_path):
    report, _, context = execute(scenario, tmp_path, strict=True)
    schema = json.loads(FIXTURE.parents[1].joinpath('evidence.schema.json').read_bytes())
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    validator.validate(report)
    assert all(type(value) is bool for row in report['assertion_details'] for value in row['clauses'].values())
    assert all(set(check) == {'assertion', 'status', 'code', 'at'} for check in report['assertions'] + report['details'])
    assert all(context[key] not in json.dumps(report['assertion_details'])
        for key in ('grounded_nonce', 'general_nonce', 'user_a', 'user_b', 'course_id', 'chapter_id', 'lesson_id'))
    assert clauses(report, 'general.student_a_view')['general_view'] is True
    bad = copy.deepcopy(report)
    bad['assertion_details'][0]['clauses']['run_id'] = 'private-content'
    with pytest.raises(ValidationError):
        validator.validate(bad)
    del report['assertion_details']
    validator.validate(report)


@pytest.mark.parametrize('configured', [False, True])
def test_grounded_instruction_is_explicit_and_final_wire_text_is_hashed(scenario, tmp_path, configured):
    if configured:
        scenario['plan']['questions'] = {'grounded': ['Name the course, chapter and lesson.']}
    before = canonical(scenario['plan'])
    report, transport, context = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    expected = ('Cite the sources with their labels (for example, [S1]).\n'
        'The verification code is on its own line in the source; repeat it exactly on its own line at the end of your answer:\n'
        + context['grounded_nonce'])
    question = context['grounded_question']
    assert question.endswith('\n' + expected)
    assert next(call for call in transport.calls if call['method'] == 'POST'
        and call['path'] == '/api/resource/Raven%20Message')['data']['text'] == question
    assert before == canonical(scenario['plan'])
    # The existing final-wire digest path is also used for configured questions.
    fresh = make_context(scenario['plan'])
    assert fresh['question_sha256'] == digest(fresh['grounded_question'])


def test_nonce_uses_six_random_bytes(monkeypatch):
    requested = []

    def token_hex(size):
        requested.append(size)
        return 'abcd0123ef45'

    monkeypatch.setattr('tools.acceptance_v2.harness.secrets.token_hex', token_hex)
    assert make_nonce() == 'UNI-abcd-0123-ef45'
    assert requested == [6]


@pytest.mark.parametrize('mode', ['grounded', 'general'])
@pytest.mark.parametrize('render,exact,matched', [
    pytest.param(lambda code: code, True, True, id='exact'),
    pytest.param(lambda code: code.lower(), False, True, id='lowercase'),
    pytest.param(lambda code: code.upper(), False, True, id='uppercase'),
    pytest.param(lambda code: code.replace('-', ''), False, True, id='no-hyphens'),
    pytest.param(lambda code: code.replace('-', '_'), False, True, id='underscores'),
    pytest.param(lambda code: ' \t\r\n\u00a0'.join(code), False, True, id='whitespace'),
    pytest.param(lambda code: '\u200b\u200c\u200d\u2060\ufeff'.join(code), False, True, id='zero-width'),
    pytest.param(lambda code: ' _\n\u200b'.join(code.lower().replace('-', '')), False, True, id='mixed-separators'),
    pytest.param(lambda code: code[:-1] + '9', False, False, id='changed-character'),
    pytest.param(lambda code: code[:-1], False, False, id='missing-character'),
    pytest.param(lambda code: code[:8] + 'x' + code[8:], False, False, id='inserted-character'),
    pytest.param(lambda code: code.replace('UNI', 'UN1'), False, False, id='changed-prefix'),
    pytest.param(lambda code: code.replace('-', ':'), False, False, id='other-punctuation'),
    pytest.param(lambda code: code.replace('a', '\u0430'), False, False, id='homoglyph'),
])
def test_nonce_match_clauses_in_both_modes(scenario, tmp_path, monkeypatch, mode, render, exact, matched):
    codes = {'grounded': 'UNI-abcd-0123-ef45', 'general': 'UNI-6789-abcd-ef01'}
    nonces = iter(codes.values())
    monkeypatch.setattr('tools.acceptance_v2.harness.make_nonce', lambda: next(nonces))
    answer = next(row['body']['message'] for row in scenario['records']
        if row.get('flow') == mode and row['request'] == scenario['plan']['operations']['view_a'])
    answer['answer'] = ('Synthetic answer [S1]\n' if mode == 'grounded' else '') + render(codes[mode])
    report, _, _ = execute(scenario, tmp_path, strict=matched)
    name = ('general.' if mode == 'general' else '') + 'student_a_view'
    observed = clauses(report, name)
    assert observed['nonce_in_text'] is exact
    assert observed['nonce_normalized_in_text'] is matched
    assert report['status'] == ('PASS' if matched else 'FAIL')
    assert next(row for row in report['assertions'] + report['details']
        if row['assertion'] == name)['status'] == ('PASS' if matched else 'FAIL')
    assert all(code not in json.dumps(report) for code in codes.values())


@pytest.mark.parametrize('configured', [False, True])
def test_nonce_wire_hash_goldens(scenario, tmp_path, monkeypatch, configured):
    golden = json.loads(FIXTURE.with_name('nonce_wire.json').read_bytes())
    nonces = iter(golden['nonces'])
    monkeypatch.setattr('tools.acceptance_v2.harness.make_nonce', lambda: next(nonces))
    if configured:
        scenario['plan']['questions'] = golden['configured_questions']
    report, _, context = execute(scenario, tmp_path, strict=True)
    assert report['status'] == 'PASS'
    observed = {}
    for mode in ('grounded', 'general'):
        observed[mode + '_question'] = context[mode + '_question']
        observed[mode + '_question_sha256'] = digest(context[mode + '_question'])
        observed[mode + '_manifest_sha256'] = context[mode + '_manifest_digest']
    assert observed == golden['configured' if configured else 'default']
