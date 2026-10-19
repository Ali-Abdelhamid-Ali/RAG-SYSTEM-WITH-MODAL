import json

import pytest

from tools.acceptance_v2.error_log import classify_error_logs, main


def window(*groups, before=203, after=266):
    return {'error_count_before': before, 'error_count_after': after, 'error_groups': list(groups)}


def test_phase4_delta_63_is_62_session_stops_and_one_real_failure():
    result = classify_error_logs(window({'method': 'Session Stopped', 'n': 62},
        {'method': 'motc_web_chat install: failed bot step', 'n': 1}))
    assert result == {'error_delta': 63, 'session_stopped': 62, 'other_errors': 1, 'complete': True, 'passed': False}


def test_only_session_stopped_does_not_fail_deployment():
    assert classify_error_logs(window({'method': 'Session Stopped', 'n': 63}))['passed']
    assert classify_error_logs(window(before=266, after=266))['passed']


@pytest.mark.parametrize('method', ['', 'Session Stopped: private detail', 'session stopped', ' Session Stopped', 'Session Stopped\n'])
def test_only_exact_native_method_is_excluded(method):
    result = classify_error_logs(window({'method': method, 'n': 63}))
    assert result['other_errors'] == 63 and not result['passed']


@pytest.mark.parametrize('count', [62, 64])
def test_missing_or_overlapping_error_rows_fail_closed(count):
    result = classify_error_logs(window({'method': 'Session Stopped', 'n': count}))
    assert not result['complete'] and not result['passed']


@pytest.mark.parametrize('count', [True, -1, 0, '63'])
def test_invalid_group_count_refused(count):
    with pytest.raises(ValueError):
        classify_error_logs(window({'method': 'Session Stopped', 'n': count}))


@pytest.mark.parametrize('before,after', [(True, 266), (267, 266), (-1, 266), (203, '266')])
def test_invalid_error_log_window_refused(before, after):
    with pytest.raises(ValueError):
        classify_error_logs(window(before=before, after=after))


def test_cli_redacts_remote_method_traceback_and_paths(tmp_path, capsys):
    evidence = tmp_path / 'private-evidence.json'
    evidence.write_text(json.dumps({'phase4': window({'method': 'SYNTHETIC PRIVATE CANARY', 'n': 63,
        'error': 'PRIVATE TRACEBACK'})}))
    assert main(['--evidence', str(evidence)]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)['other_errors'] == 63
    assert 'PRIVATE' not in out.out + out.err and str(evidence) not in out.out + out.err
    evidence.write_text('SYNTHETIC PRIVATE CANARY')
    assert main(['--evidence', str(evidence)]) == 2
    assert json.loads(capsys.readouterr().out) == {'passed': False, 'error': 'invalid_error_log_evidence'}
    evidence.write_text(json.dumps(window({'method': 'Session Stopped', 'n': 63})))
    assert main(['--evidence', str(evidence)]) == 0
