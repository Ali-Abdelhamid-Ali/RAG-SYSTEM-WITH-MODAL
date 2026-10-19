"""Recorded metadata transports: no Frappe import, network, DB or production writes."""
import json
import stat
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib import error

import pytest

from tools.press_rollout import core

FIXTURES = Path(__file__).with_name('fixtures')


@pytest.fixture
def plan():
    return core.load_json(FIXTURES / 'plan.json')


@pytest.fixture
def evidence():
    value = core.load_json(FIXTURES / 'evidence.json')
    value['collected_at'] = datetime.now(timezone.utc).isoformat()
    return value


class RecordedPress:
    def __init__(self, plan):
        self.responses = core.load_json(FIXTURES / 'responses.json')['responses']
        self.calls = []
        self.plan = plan
        self.raise_on_send = False
        self.complete_on_send = True

    def call(self, req):
        self.calls.append(deepcopy(req))
        if req['method'] == 'GET':
            return deepcopy(self.responses[core.digest(req)])
        step = next(s for s in self.plan['steps'] if s.get('request') == req)
        if self.complete_on_send:
            self.finish(step)
        if self.raise_on_send:
            raise OSError('PRIVATE-ERROR-WITH-TOKEN-AND-PROMPT')
        return {'message': None}

    def finish(self, step):
        for after in step['after']:
            self.responses[core.digest(after['request'])] = after['expect']

    def writes(self):
        return [r for r in self.calls if r['method'] != 'GET']


def test_fixture_plan_complete_and_dry_runs_are_offline(plan, tmp_path, capsys):
    core.validate_plan(plan)
    assert tuple(s['id'] for s in plan['steps']) == core.FORWARD
    for mode in ('plan', 'apply'):
        with patch.object(core, 'Press', side_effect=AssertionError):
            assert core.main(mode, ['--dry-run', '--plan', str(FIXTURES / 'plan.json'), '--journal', str(tmp_path / 'never')]) == 0
        output = json.loads(capsys.readouterr().out)
        assert [s['id'] for s in output['steps']] == list(core.FORWARD)
    assert list(tmp_path.iterdir()) == []


def test_plan_direct_entry_prints_full_fixture_plan():
    result = subprocess.run([sys.executable, 'tools/press_rollout/plan.py', '--dry-run', '--plan', str(FIXTURES / 'plan.json'), '--fixture', str(FIXTURES / 'responses.json'), '--evidence', str(FIXTURES / 'evidence.json')], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    result = json.loads(result.stdout)
    assert result['steps'][-1]['id'] == 'postflight'
    assert result['preflight']['checks']['fresh_inventory'] is False


def test_preflight_reads_only_and_reports_worker_typo(plan, evidence):
    api = RecordedPress(plan)
    result = core.preflight(plan, api, evidence)
    assert result['ready']
    assert not result['checks']['files_declared']
    assert not result['checks']['worker_key_corrected']
    assert not api.writes()
    assert core.preflight(plan, core.Fixture({'responses': api.responses}), evidence) == result


@pytest.mark.parametrize('total,free,peak,ok', [
    (400, 100, 30, True), (400, 99, 30, False), (500, 120, 30, False),
    (400, 120, 51, False), (400, 122, 51, True), (400, 0, 0, False),
])
def test_disk_gate_both_thresholds_and_peak(plan, evidence, total, free, peak, ok):
    evidence['disk'].update(total_bytes=total * core.GIB, free_bytes=free * core.GIB, build_peak_bytes=peak * core.GIB)
    assert core.preflight(plan, RecordedPress(plan), evidence)['checks']['disk_build_gate'] is ok


@pytest.mark.parametrize('change', ['stale', 'future', 'naive', 'wrong_release', 'wrong_host', 'nan'])
def test_bad_inventory_blocks_preflight(plan, evidence, change):
    if change == 'stale': evidence['collected_at'] = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    if change == 'future': evidence['collected_at'] = (datetime.now(timezone.utc) + timedelta(minutes=6)).isoformat()
    if change == 'naive': evidence['collected_at'] = '2026-10-19T00:00:00'
    if change == 'wrong_release': evidence['subject'] = '0' * 40
    if change == 'wrong_host': evidence['disk']['server'] = 'another-host'
    if change == 'nan': evidence['disk']['free_bytes'] = float('nan')
    assert not core.preflight(plan, RecordedPress(plan), evidence)['ready']


def test_live_binding_change_blocks_before_any_mutation(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    api.responses[core.digest(plan['reads']['site'])]['data'][0]['bench'] = 'another-bench'
    with pytest.raises(core.Refused, match='preflight_blocked'):
        core.apply(plan, api, evidence, tmp_path / 'journal')
    assert not api.writes()


def test_apply_is_read_first_verified_resumable_and_private(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    journal = tmp_path / 'journal.json'
    first = core.apply(plan, api, evidence, journal, through='backup-site')
    assert first['status'] == 'paused_at_step'
    second = core.apply(plan, api, evidence, journal)
    assert second == {'status': 'verified_ai_remains_off', 'verified_steps': 15}
    writes = len(api.writes())
    core.apply(plan, api, evidence, journal)
    assert len(api.writes()) == writes == sum(s['kind'] == 'rest' for s in plan['steps'])
    for index, req in enumerate(api.calls):
        if req['method'] != 'GET':
            assert index >= 2 and api.calls[index - 1]['method'] == 'GET'
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert set(json.loads(journal.read_text())) == {'plan_sha256', 'steps'}
    assert 'PRIVATE' not in journal.read_text()


def test_unknown_commit_never_resends_even_when_postcondition_not_visible(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    api.raise_on_send = True
    api.complete_on_send = False
    path = tmp_path / 'journal'
    with pytest.raises(core.Refused, match='outcome_unknown_no_retry'):
        core.apply(plan, api, evidence, path)
    assert json.loads(path.read_text())['steps']['ai-off'] == 'unknown'
    assert 'PRIVATE' not in path.read_text()
    for _ in range(2):
        with pytest.raises(core.Refused, match='outcome_unknown_no_retry'):
            core.apply(plan, api, evidence, path)
    assert len(api.writes()) == 1
    api.finish(plan['steps'][1])
    core.apply(plan, api, evidence, path, through='ai-off')
    assert len(api.writes()) == 1


def test_submitted_async_job_only_polls_on_resume(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    api.complete_on_send = False
    path = tmp_path / 'journal'
    with pytest.raises(core.Refused, match='verification_pending'):
        core.apply(plan, api, evidence, path, attempts=1)
    assert json.loads(path.read_text())['steps']['ai-off'] == 'submitted'
    with pytest.raises(core.Refused, match='verification_pending'):
        core.apply(plan, api, evidence, path, attempts=1)
    assert len(api.writes()) == 1
    api.finish(plan['steps'][1])
    core.apply(plan, api, evidence, path, through='ai-off')
    assert len(api.writes()) == 1


def test_drift_stops_before_post(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    step = plan['steps'][1]
    api.responses[core.digest(step['before'][0]['request'])] = {'data': [{'key': 'unexpected'}]}
    with pytest.raises(core.Refused, match='precondition_drift'):
        core.apply(plan, api, evidence, tmp_path / 'journal')
    assert not api.writes()


def test_low_disk_rechecked_at_build(plan, evidence, tmp_path):
    api = RecordedPress(plan)
    path = tmp_path / 'journal'
    core.apply(plan, api, evidence, path, through='candidate')
    count = len(api.writes())
    evidence['disk']['free_bytes'] = 50 * core.GIB
    with pytest.raises(core.Refused, match='preflight_blocked'):
        core.apply(plan, api, evidence, path)
    assert len(api.writes()) == count


def test_missing_gate_and_changed_plan_stop(plan, evidence, tmp_path):
    evidence['gates']['rehearsal']['passed'] = False
    api = RecordedPress(plan)
    path = tmp_path / 'journal'
    with pytest.raises(core.Refused, match='evidence_gate_pending'):
        core.apply(plan, api, evidence, path)
    assert not any(r['path'].endswith('site.backup') for r in api.writes())
    changed = deepcopy(plan)
    changed['export_commit'] = 'c' * 40
    with pytest.raises(core.Refused, match='journal_plan_changed'):
        core.apply(changed, api, evidence, path)


def test_fixture_cannot_be_used_for_apply(plan, evidence, tmp_path, capsys):
    with pytest.raises(core.Refused, match='fixture_write_refused'):
        core.apply(plan, core.Fixture({'responses': {}}), evidence, tmp_path / 'journal')
    assert core.main('apply', ['--plan', str(FIXTURES / 'plan.json'), '--fixture', str(FIXTURES / 'responses.json'), '--yes']) == 2
    assert 'fixture_write_refused' in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_yes_and_reviewed_digest_required_before_mutation(tmp_path, capsys):
    api = RecordedPress(core.load_json(FIXTURES / 'plan.json'))
    with patch.object(core, 'Press', return_value=api):
        assert core.main('apply', ['--plan', str(FIXTURES / 'plan.json'), '--url', 'https://press.example', '--journal', str(tmp_path / 'journal')]) == 2
    assert 'yes_journal_digest_required' in capsys.readouterr().out
    assert not api.calls


@pytest.mark.parametrize('mutation', ['site', 'method', 'incomplete', 'uninstall', 'empty_check', 'enable', 'source_monorepo', 'autodeploy'])
def test_invalid_or_dangerous_plans_refused(plan, mutation):
    if mutation == 'site': plan['site'] = 'other.example'
    if mutation == 'method': plan['steps'][1]['request']['path'] = '/api/method/frappe.client.set_value'
    if mutation == 'incomplete': plan['steps'].pop(10)
    if mutation == 'uninstall': plan['steps'][-3]['request']['path'] = '/api/method/press.api.site.uninstall_app'
    if mutation == 'empty_check': plan['steps'][1]['after'][0]['expect'] = {}
    if mutation == 'enable': plan['steps'][1]['request']['body']['config'][0]['value'] = True
    if mutation == 'source_monorepo': plan['steps'][4]['request']['body']['repository_url'] = 'https://github.com/example/monorepo'
    if mutation == 'autodeploy': plan['steps'][8]['request']['body']['deploy_after_build'] = True
    with pytest.raises(core.Refused): core.validate_plan(plan)


def test_checks_cannot_accept_extra_rows_missing_fields_or_bool_as_int():
    assert not core.contains({'data': [1, 2]}, {'data': [1]})
    assert not core.contains({'data': [{}]}, {'data': [{'status': 'Success'}]})
    assert not core.contains(True, 1)


def test_rollback_order_and_compatibility_stop_before_candidate(evidence, tmp_path):
    plan = core.load_json(FIXTURES / 'rollback.json')
    core.validate_plan(plan)
    assert tuple(s['id'] for s in plan['steps']) == core.REVERSE
    api = RecordedPress(plan)
    api.responses[core.digest(plan['reads']['bench'])]['data'][0]['candidate'] = plan['current_candidate']
    evidence['gates']['schema-compatible']['passed'] = False
    with pytest.raises(core.Refused, match='evidence_gate_pending'):
        core.apply(plan, api, evidence, tmp_path / 'journal')
    assert all(r['path'].endswith(('site.update_config', 'site.backup')) for r in api.writes())


@pytest.mark.parametrize('url', ['http://press.example', 'https://key:secret@press.example', 'https://press.example/api', 'https://press.example?token=x'])
def test_https_origin_required(url):
    with pytest.raises(core.Refused, match='https_origin_required'): core.Press(url)


def test_private_file_and_redacted_http_error(tmp_path, monkeypatch, capsys):
    token = tmp_path / 'token'
    token.write_text('fixture_key:fixture_secret')
    token.chmod(0o644)
    with pytest.raises(core.Refused, match='private_token_file'): core.Press('https://press.example', token)
    token.chmod(0o600)
    api = core.Press('https://press.example', token)
    api.opener.open = lambda *_a, **_k: (_ for _ in ()).throw(error.URLError('PRIVATE-TOKEN-AND-PROMPT'))
    with pytest.raises(core.Refused, match='press_request_failed') as exc:
        api.call({'method': 'GET', 'path': '/api/resource/Bench'})
    assert 'PRIVATE' not in str(exc.value)
    assert not capsys.readouterr().out


def test_redirects_and_path_escape_refused():
    with pytest.raises(core.Refused, match='redirect_refused'):
        core.NoRedirect().redirect_request(None, None, 302, None, {}, 'https://attacker.example')
    for path in ('https://attacker.example', '/api/resource/Bench/..', '/api/resource/Bench/a%2Fb', '/api/resource/Bench?x=secret'):
        with pytest.raises(core.Refused): core.validate_request({'method':'GET','path':path})


def test_journal_lock_and_symlink_refused(plan, evidence, tmp_path):
    path = tmp_path / 'journal'
    with core.journal_lock(path):
        with pytest.raises(core.Refused, match='journal_busy'):
            core.apply(plan, RecordedPress(plan), evidence, path)
    path.symlink_to(tmp_path / 'target')
    with pytest.raises(core.Refused, match='journal_symlink'):
        core.apply(plan, RecordedPress(plan), evidence, path)


def test_get_method_cannot_mutate_in_dry_run():
    for method in ('press.api.bench.rebuild', 'press.api.site.migrate', 'press.api.site.install_app'):
        with pytest.raises(core.Refused, match='read_method_not_allowlisted'):
            core.validate_request({'method': 'GET', 'path': '/api/method/' + method})


def test_relabelled_step_cannot_build_before_backup(plan):
    plan['steps'][1]['request'] = deepcopy(plan['steps'][8]['request'])
    with pytest.raises(core.Refused, match='step_endpoint_mismatch'):
        core.validate_plan(plan)


def test_backup_must_include_files(plan):
    plan['steps'][10]['request']['body']['with_files'] = False
    with pytest.raises(core.Refused, match='backup_files_required'):
        core.validate_plan(plan)


def test_separate_builder_has_independent_disk_gate(plan, evidence):
    plan['builder'] = 'separate-builder.example'
    api = RecordedPress(plan)
    assert not core.preflight(plan, api, evidence)['ready']
    evidence['builder_disk'] = dict(evidence['disk'], server=plan['builder'])
    assert core.preflight(plan, api, evidence)['ready']
    evidence['builder_disk']['free_bytes'] = 50 * core.GIB
    assert not core.preflight(plan, api, evidence)['ready']
