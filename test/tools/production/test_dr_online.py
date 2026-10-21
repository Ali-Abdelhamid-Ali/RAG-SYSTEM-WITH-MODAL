"""Real envelope/shell round trips with a fake Docker daemon; no network/GPU."""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from infrastructure.production import dr
from scr.DB.models.library_v2 import Base
from tools.production import dr_backup


@pytest.fixture
def online_env(tmp_path, monkeypatch):
    scratch, root, state, binaries = (tmp_path / name for name in ('scratch', 'backups', 'state', 'bin'))
    for path in (scratch, root, state, binaries):
        path.mkdir(mode=0o700)
    journal = state / 'tombstones.jsonl'
    journal.write_text('')
    journal.chmod(0o600)
    ready = state / 'readers-ready.json'
    ready.write_text('LIVE-READINESS-MUST-SURVIVE')
    key = tmp_path / 'backup.key'
    key.write_text(secrets.token_hex(64))
    key.chmod(0o600)
    tables = {'rag_alembic_version': 1, 'rag_result_outbox': 1, 'rag_library_jobs': 0}
    sql = '-- MariaDB dump\n'
    for name, count in tables.items():
        sql += 'CREATE TABLE `' + name + '` (\n `value` text\n) ENGINE=InnoDB;\n'
        if count:
            value = dr.SCHEMA_REVISION if name == 'rag_alembic_version' else 'SYNTHETIC-OUTBOX'
            sql += "INSERT INTO `" + name + "` VALUES ('" + value + "');\n"
    sql += '-- Dump completed on 2026-10-21\n'
    daemon = tmp_path / 'daemon.json'
    daemon.write_text(json.dumps({'dump': base64.b64encode(gzip.compress(sql.encode())).decode(), 'tables': tables,
                                 'columns': {**{name: list(table.columns.keys()) for name, table in Base.metadata.tables.items()},
                                             'rag_alembic_version': ['version_num']},
                                 'volumes': {'rag-assistant-' + name: {'data': base64.b64encode(name.encode()).decode()}
                                             for name in ('library-originals', 'lms-sync-reports', 'sandbox-input', 'sandbox-output')}}))
    fake = Path(__file__).with_name('fake_online_docker.py')
    executable = binaries / 'docker'
    executable.write_text("#!/bin/sh\nexec '" + sys.executable + "' '" + str(fake) + "' \"$@\"\n")
    executable.chmod(0o700)
    # Python invoked by backup-lib.sh must be the test environment's Python.
    (binaries / 'python3').symlink_to(sys.executable)
    settings = {'RAG_BACKUP_DIR': str(root), 'RAG_DR_SCRATCH_DIR': str(scratch), 'RAG_DR_ENCRYPTED_SCRATCH': '1',
                'RAG_DR_STATE_DIR': str(state), 'RAG_BACKUP_KEY_FILE': str(key), 'RAG_ROOT': str(tmp_path),
                'RAG_ENV_FILE': '', 'RAG_RELEASE_ENV': '', 'RAG_COMPOSE_FILE': str(tmp_path / 'compose.json'),
                'ONLINE_DAEMON': str(daemon), 'ONLINE_CALLS': str(tmp_path / 'calls.jsonl'),
                'PATH': str(binaries) + os.pathsep + os.environ['PATH']}
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    return settings


def daemon_change(env, **changes):
    path = Path(env['ONLINE_DAEMON'])
    state = json.loads(path.read_text())
    state.update(changes)
    path.write_text(json.dumps(state))


def test_online_capture_encrypts_outbox_files_and_journal_without_lifecycle(online_env, tmp_path):
    backup = dr_backup.online_backup(min_free_mb=0)
    assert {p.name for p in backup.iterdir()} == {'envelope.json', 'payload.enc'}
    # The existing Python verify subcommand accepts the versioned online format.
    dr_backup.verify_backup(backup)
    # Legacy restore must refuse /2 before any datastore call; it would omit
    # the newly required sandbox volumes and journal evidence.
    with pytest.raises(dr.Refused):
        dr_backup.script('restore.sh', backup)
    unpacked = tmp_path / 'unpacked'
    dr.unseal(backup, unpacked, Path(online_env['RAG_BACKUP_KEY_FILE']))
    manifest = json.loads((unpacked / 'manifest.json').read_text())
    assert manifest['consistency'] == 'online-ledger-fenced' and manifest['writers_stopped'] is False
    assert manifest['mariadb']['tables']['rag_result_outbox'] == 1
    assert set(manifest['online']['volumes']) == {'sandbox-input', 'sandbox-output'}
    assert (unpacked / 'state/tombstones.jsonl').exists()
    assert not (unpacked / 'state/readers-ready.json').exists()
    assert (Path(online_env['RAG_DR_STATE_DIR']) / 'readers-ready.json').read_text() == 'LIVE-READINESS-MUST-SURVIVE'
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())
    calls = [json.loads(line) for line in Path(online_env['ONLINE_CALLS']).read_text().splitlines()]
    assert not any(set(call) & {'stop', 'start', 'restart', 'recreate', 'up', 'down'} for call in calls)
    assert any('--single-transaction' in part for call in calls for part in call)
    assert any('/collections/c1/snapshots?wait=true' in call for call in calls)


def test_same_count_aba_index_write_invalidates_entire_capture_and_retries_bounded(online_env, monkeypatch):
    daemon_change(online_env, churn=True)
    monkeypatch.setattr(dr_backup.time, 'sleep', lambda *_: None)
    with pytest.raises(dr.Refused, match='online_fence_changed'):
        dr_backup.online_backup(min_free_mb=0, attempts=2)
    state = json.loads(Path(online_env['ONLINE_DAEMON']).read_text())
    assert state['snapshots'] == state['dumps'] == 2
    assert not [p for p in Path(online_env['RAG_BACKUP_DIR']).iterdir() if not p.name.startswith('.')]
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())


@pytest.mark.parametrize('changes,reason', [({'busy': 1}, 'online_writers_busy'), ({'engine': 'MyISAM'}, 'online_engine_incompatible')])
def test_online_capture_refuses_unknown_writer_or_nontransactional_engine_before_dump(online_env, monkeypatch, changes, reason):
    daemon_change(online_env, **changes)
    monkeypatch.setattr(dr_backup.time, 'sleep', lambda *_: None)
    with pytest.raises(dr.Refused, match=reason):
        dr_backup.online_backup(min_free_mb=0, attempts=2)
    assert json.loads(Path(online_env['ONLINE_DAEMON']).read_text()).get('dumps', 0) == 0


def test_helper_initializes_private_qdrant_response_and_deterministic_errors_do_not_wait(online_env, monkeypatch):
    assert json.loads(dr_backup.helper(dict(os.environ), 'qdrant_api GET /collections'))['result']['collections']
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())
    def defective(*_args, **_kwargs):
        raise dr.CommandFailed(configuration=True)
    monkeypatch.setattr(dr_backup, 'helper', defective)
    monkeypatch.setattr(dr_backup.time, 'sleep', lambda *_: pytest.fail('configuration defects must refuse immediately'))
    with pytest.raises(dr.Refused, match='helper_configuration_failed'):
        dr_backup.wait_datastores(dict(os.environ))


def test_readiness_retries_transient_startup_then_checks_both_datastores(monkeypatch):
    calls = []
    def probe(_env, code, **_kwargs):
        calls.append(code)
        if len(calls) == 1:
            raise dr.CommandFailed()
        return b'1'
    monkeypatch.setattr(dr_backup, 'helper', probe)
    monkeypatch.setattr(dr_backup.time, 'sleep', lambda *_: None)
    dr_backup.wait_datastores({})
    assert calls == ['mariadb_query', 'mariadb_query', 'qdrant_api GET /collections']


def test_backup_lock_serializes_legacy_online_prune_and_deployments(online_env):
    root = Path(online_env['RAG_BACKUP_DIR'])
    with dr.coordination_lock(root), pytest.raises(dr.Refused, match='backup_deployment_lock_busy'):
        dr_backup.online_backup(min_free_mb=0)


@pytest.mark.parametrize('failure', ['load', 'migrate', 'apply', 'verify', 'replay', None])
def test_encrypted_online_drill_loads_migrates_rotates_replays_later_delete_and_destroys(online_env, tmp_path, monkeypatch, failure):
    backup = dr_backup.online_backup(min_free_mb=0)
    state = Path(online_env['RAG_DR_STATE_DIR'])
    # A later tombstone is independent of the rollback tree.
    (state / 'tombstones.jsonl').write_text(json.dumps({'sequence': 1, 'resource_ref': 'later-delete'}) + '\n')
    config = tmp_path / 'recovery-config'
    config.mkdir(mode=0o700)
    paths = {}
    for name in ('pins', 'retrieval', 'text', 'parts', 'result'):
        path = config / (name + '.json')
        path.write_text(json.dumps({'approved_origin': 'https://retrieval.invalid'}))
        path.chmod(0o600)
        paths[name] = path
    args = SimpleNamespace(backup=backup, backup_key=Path(online_env['RAG_BACKUP_KEY_FILE']),
                           journal=state / 'tombstones.jsonl', pins=paths['pins'], retrieval_pins=paths['retrieval'],
                           text_keyring=paths['text'], parts_keyring=paths['parts'], result_keyring=paths['result'],
                           scratch=Path(online_env['RAG_DR_SCRATCH_DIR']), encrypted_scratch=True, min_free_mb=0,
                           legacy=False, site='test.invalid', app_image='app:reviewed', db_image='db:reviewed', qdrant_image='qdrant:reviewed')
    calls = []
    actual_capture = dr.captured
    actual_load = dr_backup.load_contents
    monkeypatch.setattr(os, 'chown', lambda *_: None)
    def load(*params):
        calls.append('load')
        if failure == 'load':
            raise dr.Refused('load-failed')
        actual_load(*params)
    monkeypatch.setattr(dr_backup, 'load_contents', load)
    def captured(command, **kwargs):
        if command[:2] == ['docker', 'run']:
            return b'DR_IMAGE_PREFLIGHT_OK'
        if command[:2] == ['docker', 'compose'] and ('up' in command or 'down' in command):
            calls.append('destroy' if 'down' in command else 'create')
            return b''
        if command[:2] in (['docker', 'ps'], ['docker', 'network']):
            return b''
        if command[:2] == ['docker', 'compose'] and 'run' in command:
            stage = ('migrate' if 'alembic' in command else 'recover' if '--recover-online-jobs' in command
                     else 'apply' if '--apply' in command else 'verify' if '--verify-only' in command
                     else 'replay' if '--restore-reconcile' in command else 'dry-run')
            calls.append(stage)
            if failure == stage:
                raise dr.Refused(stage + '-failed')
            if stage == 'replay':
                return json.dumps({**dr.journal_state(state), 'reconciled': True, 'writers_drained': True, 'readback_verified': True}).encode()
            return json.dumps({'ciphertext_coverage': True, 'changed': 0 if stage == 'verify' else 1}).encode()
        return actual_capture(command, **kwargs)
    monkeypatch.setattr(dr, 'captured', captured)
    # Attestation comes from the fake isolated app; real approve/check still
    # validate the current journal hash, sequence, schema and pin-shaped proof.
    monkeypatch.setattr(dr, 'readiness_proof', lambda: {**dr.journal_state(state), 'format': dr.READINESS_FORMAT,
                        'schema_revision': dr.SCHEMA_REVISION,
                        'pins': {name: hashlib.sha256(paths[key].read_bytes()).hexdigest()
                                 for name, key in (('ASSISTANT_PIN_MANIFEST_FILE', 'pins'), ('ASSISTANT_RETRIEVAL_MANIFEST_FILE', 'retrieval'))}})
    if failure:
        with pytest.raises(dr.Refused, match=failure + '-failed'):
            dr_backup.drill(args)
    else:
        report = dr_backup.drill(args)
        assert report['destroyed'] and report['recovery_proven'] and report['tombstones'] == 1
        assert calls == ['create', 'load', 'migrate', 'recover', 'dry-run', 'apply', 'verify', 'replay', 'destroy']
    assert calls[-1] == 'destroy'
    assert not list(args.scratch.iterdir())
    # Production readiness was never approved or revoked by the drill.
    assert (state / 'readers-ready.json').read_text() == 'LIVE-READINESS-MUST-SURVIVE'


def test_journal_checkpoint_is_independently_encrypted_and_round_trips(online_env, tmp_path, monkeypatch):
    root = tmp_path / 'journal-backups'
    root.mkdir(mode=0o700)
    monkeypatch.setenv('RAG_JOURNAL_BACKUP_DIR', str(root))
    report = dr_backup.journal_backup(min_free_mb=0)
    restored = tmp_path / 'current-journal-copy'
    dr.unseal(root / report['backup'], restored, Path(online_env['RAG_BACKUP_KEY_FILE']))
    assert dr.journal_state(restored) == dr.journal_state(Path(online_env['RAG_DR_STATE_DIR']))
    assert not (restored / 'readers-ready.json').exists()


@pytest.mark.parametrize('mutation', ['journal', 'fence'])
def test_capture_refuses_journal_or_marker_changes_even_with_identical_sql(online_env, monkeypatch, mutation):
    actual = dr_backup.snapshot_collections
    state = Path(online_env['RAG_DR_STATE_DIR'])
    def snapshot(env, backup):
        value = actual(env, backup)
        if mutation == 'journal':
            with (state / 'tombstones.jsonl').open('a') as stream:
                stream.write(json.dumps({'sequence': 1, 'resource_ref': 'late-delete'}) + '\n')
        else:
            dr.atomic_json(state / 'online-fence.json', {'replaced': True})
        return value
    monkeypatch.setattr(dr_backup, 'snapshot_collections', snapshot)
    with pytest.raises(dr.Refused, match='online_fence_changed'):
        dr_backup.online_backup(min_free_mb=0, attempts=1)
    assert not [p for p in Path(online_env['RAG_BACKUP_DIR']).iterdir() if not p.name.startswith('.')]
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())


def test_seal_failure_removes_partial_and_retains_live_readiness(online_env, monkeypatch):
    actual = dr.seal
    def interrupted(source, target, key):
        actual(source, target, key)
        raise dr.Refused('encryption-interrupted')
    monkeypatch.setattr(dr, 'seal', interrupted)
    with pytest.raises(dr.Refused, match='encryption-interrupted'):
        dr_backup.online_backup(min_free_mb=0, attempts=1)
    assert not [p for p in Path(online_env['RAG_BACKUP_DIR']).iterdir() if not p.name.startswith('.')]
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())
    assert (Path(online_env['RAG_DR_STATE_DIR']) / 'readers-ready.json').read_text() == 'LIVE-READINESS-MUST-SURVIVE'


def test_only_explicit_maintenance_cli_can_forward_to_service_stopping_shell(monkeypatch, capsys):
    calls = []
    def shell(*args):
        calls.append(args)
        return b'/backups/20261021T000000Z\n'
    monkeypatch.setattr(dr_backup, 'script', shell)
    monkeypatch.setattr(dr_backup, 'online_backup', lambda **_: Path('/backups/20261021T000000Z'))
    assert dr_backup.main(['backup']) == 0
    assert calls == []
    assert dr_backup.main(['offline-backup', '--label', 'pre-upgrade', '--keep', '96']) == 0
    assert calls == [('backup.sh', '--keep', '96', '--label', 'pre-upgrade')]
    assert 'OFFLINE_BACKUP_COMPLETE' in capsys.readouterr().out
