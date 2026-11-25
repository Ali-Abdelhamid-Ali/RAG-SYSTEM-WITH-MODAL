"""Exercise deployment failure and replay with stubbed Compose commands."""
import os
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[3]


def _case(tmp_path: Path, *, already_live: bool, backup_fails: bool, migration_fails: bool = False, unhealthy: bool = False):
    root = tmp_path / 'root'
    old, new = root / 'releases' / ('b' * 40), root / 'releases' / ('a' * 40)
    for release in (old, new):
        (release / 'tools/production').mkdir(parents=True)
        (release / 'release-manifest.json').write_text('{"alembic_head":"same"}')
        (release / 'tools/production/backup-lib.sh').write_text('WRITER_SERVICES="api dispatcher raven-inbox library-worker"\n')
        (release / 'tools/production/install_release.sh').write_text('#!/bin/bash\nprintf "activate\\n" >> "$TEST_LOG"\n')
    if migration_fails:
        (new / 'release-manifest.json').write_text('{"alembic_head":"different"}')
    backup = old / 'tools/production/backup.sh'
    backup.write_text('#!/bin/bash\nprintf "backup\\n" >> "$TEST_LOG"\nexit "${BACKUP_FAIL:-0}"\n')
    backup.chmod(0o755)
    (root / 'current').symlink_to(new if already_live else old)
    (root / 'ci/state').mkdir(parents=True)
    (root / 'ci/state/live-gpu').write_text('c' * 40)
    (root / 'ci/state/previous-gpu').write_text('c' * 40)
    (root / 'incoming').mkdir()
    (root / 'ops').mkdir()
    (root / 'ops/dc.sh').write_text('dc() { printf "dc %s\\n" "$*" >> "$TEST_LOG"; if [ "$1" = ps ]; then python3 -c \'import json,os; [print(json.dumps({"Service":s,"State":"running","Health":"unhealthy" if os.getenv("UNHEALTHY")=="1" else "healthy"})) for s in "auth-replay redis qdrant mariadb-rag gateway api raven-inbox library-worker dispatcher".split()]\'; fi; }; dcr() { dc "$@"; [ "${MIGRATION_FAIL:-0}" = 0 ]; }\n')
    bundle = tmp_path / ('release-' + 'a' * 40)
    bundle.mkdir()
    (bundle / 'SHA256SUMS').write_text('')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in {'flock': 'exit 0', 'sha256sum': 'exit 0', 'sudo': 'shift 2; exec "$@"', 'sleep': 'exit 0'}.items():
        executable = bin_dir / name
        executable.write_text('#!/bin/bash\n' + body + '\n')
        executable.chmod(0o755)
    script = tmp_path / 'deploy.sh'
    script.write_text((ROOT / 'infrastructure/ci/deploy.sh').read_text().replace('ROOT=/opt/rag-assistant', f'ROOT={root}'))
    log = tmp_path / 'calls'
    env = dict(os.environ, PATH=f'{bin_dir}:/usr/bin:/bin', TEST_LOG=str(log), BACKUP_FAIL='1' if backup_fails else '0', MIGRATION_FAIL='1' if migration_fails else '0', UNHEALTHY='1' if unhealthy else '0')
    result = subprocess.run(['bash', str(script), str(bundle), 'f' * 64, 'c' * 40], env=env, capture_output=True, text=True)
    return result, log.read_text() if log.exists() else ''


def test_backup_failure_restores_stopped_writers(tmp_path: Path):
    result, calls = _case(tmp_path, already_live=False, backup_fails=True)
    assert result.returncode != 0
    assert 'dc stop api dispatcher raven-inbox library-worker' in calls
    assert 'dc up -d --no-deps dispatcher' in calls


def test_replay_of_active_release_still_restarts_and_checks_services(tmp_path: Path):
    result, calls = _case(tmp_path, already_live=True, backup_fails=False)
    assert result.returncode == 0, result.stderr
    assert 'dc up -d --no-deps dispatcher' in calls
    assert 'dc ps --all --format json' in calls


def test_partial_migration_leaves_writers_stopped_and_persists_recovery_marker(tmp_path: Path):
    result, calls = _case(tmp_path, already_live=False, backup_fails=False, migration_fails=True)
    assert result.returncode != 0
    assert 'dc up -d --no-deps dispatcher' not in calls
    state = tmp_path / 'root/ci/state'
    assert (state / 'schema-transition').exists()
    assert (state / 'deploy-phase').read_text().strip() == 'schema-recovery-required'


def test_failed_recovery_is_not_reported_as_recovered_when_unhealthy(tmp_path: Path):
    result, calls = _case(tmp_path, already_live=False, backup_fails=True, unhealthy=True)
    assert result.returncode != 0
    assert 'dc ps --all --format json' in calls
    assert (tmp_path / 'root/ci/state/deploy-phase').read_text().strip() == 'recovery-failed'
