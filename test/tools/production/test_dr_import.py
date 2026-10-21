"""Run the runbook entrypoint outside pytest's import path and module cache."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

# Reuse the fake transport fixture, not a root fixture or any live services.
from test.tools.production.test_dr_online import daemon_change, online_env  # noqa: F401
from tools.production import dr_backup


@pytest.fixture
def clean_checkout(tmp_path):
    root = Path(__file__).resolve().parents[3]
    checkout = tmp_path / 'tools-checkout'
    checkout.mkdir()
    archive = subprocess.run(['git', 'archive', 'HEAD'], cwd=root, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        stream.extractall(checkout, filter='data')
    # Include the candidate diff, just as the final committed tools checkout will.
    for name in ('tools/production/dr_backup.py', 'infrastructure/production/dr.py',
                 'tools/production/reencrypt.py', 'test/tools/production/fake_online_docker.py'):
        shutil.copyfile(root / name, checkout / name)
    return checkout


@pytest.mark.parametrize('broken_image', [False, True])
def test_runbook_drill_clean_host_subprocess(online_env, clean_checkout, tmp_path, broken_image):  # noqa: F811 -- imported pytest fixture
    backup = dr_backup.online_backup(min_free_mb=0)
    state = Path(online_env['RAG_DR_STATE_DIR'])
    journal = state / 'tombstones.jsonl'
    journal.write_text(json.dumps({'sequence': 1, 'resource_ref': 'later-delete'}) + '\n')
    daemon_change(online_env, drill_checkout=str(clean_checkout))
    # Faithful missing-image-module reproduction; no pytest import cache can
    # conceal it. Git's canonical path is DB (uppercase), including on Linux.
    if broken_image:
        (clean_checkout / 'scr/DB/config.py').unlink()
    config = tmp_path / 'config'
    config.mkdir(mode=0o700)
    args = []
    for name in ('pins', 'retrieval-pins', 'text-keyring', 'parts-keyring', 'result-keyring'):
        path = config / name
        path.write_text(json.dumps({'approved_origin': 'https://retrieval.invalid'}))
        path.chmod(0o600)
        args.extend(['--' + name, str(path)])
    environment = {key: value for key, value in os.environ.items()
                   if key not in {'PYTHONPATH', 'PYTHONHOME'} and not key.startswith('RAG_')}
    # The documented command runs as root on Linux. On unprivileged developer
    # hosts only ownership is faked; all imports, CLI, helpers and crypto are real.
    if os.geteuid() != 0:
        shim = tmp_path / 'ownership-fake'
        shim.mkdir()
        (shim / 'sitecustomize.py').write_text('import os\nos.chown = lambda *args: None\n')
        environment['PYTHONPATH'] = str(shim)
    result = subprocess.run([sys.executable, 'infrastructure/production/dr.py', 'drill',
                             '--backup', str(backup), '--backup-key', online_env['RAG_BACKUP_KEY_FILE'],
                             '--journal', str(journal), '--scratch', online_env['RAG_DR_SCRATCH_DIR'],
                             '--encrypted-scratch', '--min-free-mb', '0', '--site', 'test.invalid',
                             '--app-image', 'app:reviewed', '--db-image', 'db:reviewed',
                             '--qdrant-image', 'qdrant:reviewed', *args], cwd=clean_checkout,
                            env=environment, capture_output=True, text=True, timeout=120)
    calls = [json.loads(line) for line in Path(online_env['ONLINE_CALLS']).read_text().splitlines()]
    if broken_image:
        assert result.returncode == 1
        assert 'dr_image_preflight_failed' in result.stderr
        assert '/app/scr/DB/config.py' in result.stderr
        assert 'Traceback' not in result.stderr and 'ModuleNotFoundError' not in result.stderr
        assert not any('up' in call or 'down' in call for call in calls)
    else:
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report['destroyed'] and report['recovery_proven'] and report['tombstones'] == 1
        migrations = [call for call in calls if 'alembic' in call]
        assert len(migrations) == 1 and migrations[0][-3:] == ['alembic', 'upgrade', 'head']
        assert any('--apply' in call for call in calls)
        assert any('--verify-only' in call for call in calls)
        assert any('--restore-reconcile' in call for call in calls)
        assert any('down' in call and '--volumes' in call for call in calls)
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())
    assert (state / 'readers-ready.json').read_text() == 'LIVE-READINESS-MUST-SURVIVE'
