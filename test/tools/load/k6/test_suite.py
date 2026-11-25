import os
from pathlib import Path
import shutil
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[4]
SUITE = ROOT / 'tools/load/k6'

def test_runner_rejects_remote():
    env = {**os.environ, 'BASE_URL': 'http://example.com', 'TOKENS_FILE': '/missing'}
    env.pop('RAG_K6_ALLOW_REMOTE', None)
    result = subprocess.run(['bash', str(SUITE / 'run.sh')], env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'remote BASE_URL' in result.stderr

def test_generator_rejects_remote(tmp_path):
    env = {**os.environ, 'BASE_URL': 'http://example.com'}
    result = subprocess.run(['python3', str(SUITE / 'make_tokens.py'), '--count', '1', '--output', str(tmp_path / 'x')], env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'BASE_URL must be localhost' in result.stderr

@pytest.mark.parametrize('scenario', ['smoke', 'load', 'stress', 'spike', 'soak', 'burst', 'contract'])
def test_k6_archive(scenario, tmp_path):
    if not shutil.which('docker'):
        pytest.skip('docker unavailable')
    available = subprocess.run(['docker', 'image', 'inspect', 'grafana/k6:0.54.0'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if available.returncode:
        pytest.skip('pinned k6 image unavailable; pull it first')
    token = tmp_path / 'tokens'
    token.write_text('test-token\n')
    proc = subprocess.run(['docker','run','--rm','--network','none','-v',f'{SUITE}:/suite:ro','-v',f'{token}:/tokens:ro', '-e','TOKENS_FILE=/tokens', 'grafana/k6:0.54.0','inspect',f'/suite/scenarios/{scenario}.js'], capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr

def test_runner_shell_syntax():
    result = subprocess.run(['bash', '-n', str(SUITE / 'run.sh')], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_scenario_local_modules_are_present_and_not_gitignored():
    import re

    pending = list((SUITE / 'scenarios').glob('*.js'))
    seen = set()
    while pending:
        source = pending.pop().resolve()
        if source in seen:
            continue
        seen.add(source)
        assert source.is_file(), f'missing local k6 module: {source.relative_to(ROOT)}'
        ignored = subprocess.run(['git', 'check-ignore', str(source)], cwd=ROOT, capture_output=True)
        assert ignored.returncode == 1, f'k6 module excluded from fresh worktrees: {source.relative_to(ROOT)}'
        for relative in re.findall(r"from ['\"](\.[^'\"]+)['\"]", source.read_text()):
            pending.append(source.parent / relative)
