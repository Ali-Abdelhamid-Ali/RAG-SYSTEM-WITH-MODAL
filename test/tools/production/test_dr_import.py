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
                 'tools/production/reencrypt.py', 'test/tools/production/fake_online_docker.py',
                 'infrastructure/production/runtime_guard.py', 'scr/DB/models/permit_window.py',
                 'scr/DB/models/assistant_v2.py', 'scr/main.py',
                 'alembic/versions/20261023_permit_window.py'):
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


def test_image_preflight_matches_scratch_uid_and_private_temporary_storage(monkeypatch):
    calls = []
    def capture(command):
        calls.append(command)
        return b'DR_IMAGE_PREFLIGHT_OK'
    monkeypatch.setattr(dr_backup.dr, 'captured', capture)
    dr_backup.image_preflight('app:reviewed')
    command, = calls
    assert command[command.index('--user') + 1] == '0:0'
    assert command[command.index('--tmpfs') + 1] == '/tmp:rw,noexec,nosuid,size=64m'
    assert command[command.index('--network') + 1] == 'none'
    assert '--read-only' in command and command[command.index('--cap-drop') + 1] == 'ALL'
    assert 'command.upgrade' in command[-1] and "runpy.run_path('/run/reencrypt.py'" in command[-1]


@pytest.mark.integration
def test_real_recovery_image_alembic_upgrade_head(tmp_path):
    """Opt-in: real reviewed image + disposable MariaDB, no downloads/production."""
    import time
    from types import SimpleNamespace
    from uuid import uuid4

    image = os.environ.get('RAG_DR_TEST_APP_IMAGE')
    db_image = os.environ.get('RAG_DR_TEST_DB_IMAGE')
    if not image or not db_image:
        pytest.skip('set RAG_DR_TEST_APP_IMAGE and RAG_DR_TEST_DB_IMAGE to locally loaded reviewed images')
    if os.geteuid() != 0 or sys.platform != 'linux':
        pytest.skip('real recovery scratch ownership requires a Linux root test runner')
    # Fail, rather than skip or pull, when explicitly selected images are absent.
    for candidate in (image, db_image):
        subprocess.run(['docker', 'image', 'inspect', candidate], check=True, capture_output=True)
    dr_backup.image_preflight(image)
    config = tmp_path / 'config'
    config.mkdir(mode=0o700)
    paths = {}
    for name in ('pins', 'retrieval', 'text', 'parts', 'result', 'journal'):
        path = config / name
        path.write_text(json.dumps({'approved_origin': 'https://retrieval.invalid'}) if name != 'journal' else '')
        path.chmod(0o600)
        paths[name] = path
    work = tmp_path / 'scratch'
    work.mkdir(mode=0o700)
    project = 'rag-dr-image-test-' + uuid4().hex[:12]
    args = SimpleNamespace(app_image=image, db_image=db_image, qdrant_image='unused:never-started',
                           journal=paths['journal'], pins=paths['pins'], retrieval_pins=paths['retrieval'],
                           text_keyring=paths['text'], parts_keyring=paths['parts'], result_keyring=paths['result'], site='test.invalid')
    document = dr_backup.make_config(work, args, project)
    # A fresh empty DB also traverses historical retirement revisions. This flag
    # authorizes only this disposable test schema; the real drill restores SQL.
    document['services']['mediated-writer']['environment']['RAVEN_NATIVE_PERSISTENCE_ENABLED'] = '1'
    compose = tmp_path / 'compose.json'
    compose.write_text(json.dumps(document))
    compose.chmod(0o600)
    command = ['docker', 'compose', '-p', project, '-f', str(compose)]
    try:
        subprocess.run([*command, 'up', '-d', '--no-deps', 'mariadb-rag'], check=True, capture_output=True, timeout=120)
        for _attempt in range(60):
            ready = subprocess.run([*command, 'exec', '-T', 'mariadb-rag', 'sh', '-c',
                                    'mariadb --user=rag --password="$(cat /run/secrets/app-password)" rag_assistant -e "SELECT 1"'],
                                   capture_output=True, timeout=10)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail('disposable MariaDB did not become ready')
        # Same UID0, dropped capabilities, immutable code, private /tmp and
        # scratch mounts as the actual drill, with real migration DDL.
        result = subprocess.run([*command, 'run', '--rm', '--no-deps', 'mediated-writer',
                                 '-m', 'alembic', 'upgrade', 'head'], capture_output=True, timeout=300)
        assert result.returncode == 0, 'real image Alembic upgrade failed; inspect private test evidence'
        head = subprocess.run([*command, 'exec', '-T', 'mariadb-rag', 'sh', '-c',
                               'mariadb --batch --skip-column-names --user=rag --password="$(cat /run/secrets/app-password)" '
                               'rag_assistant -e "SELECT version_num FROM rag_alembic_version"'],
                              check=True, capture_output=True, timeout=10)
        assert head.stdout.strip() == dr_backup.dr.SCHEMA_REVISION.encode()
    finally:
        subprocess.run([*command, 'down', '--volumes', '--remove-orphans'], check=True, capture_output=True, timeout=120)
