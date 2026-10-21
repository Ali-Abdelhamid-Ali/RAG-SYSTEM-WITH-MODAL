#!/usr/bin/env python3
"""Encrypted backup/verify/restore, scheduled retention, and disposable DR drills.

No production lifecycle command is issued by drill: its Compose document is
generated from scratch, with random project/network names, fresh credentials,
no ports, no external networks/volumes and no production env/config inheritance.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from infrastructure.production import dr, runtime_guard

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / 'tools/production'
ONLINE_FORMAT = 'rag-online/1'
ONLINE_BACKUP_FORMAT = 'rag-assistant-backup/2'
# Metadata-only projection of the current SQLAlchemy models (rag_library.py and
# library_v2.py). Keep the host runner stdlib-only: tests execute these exact
# projections against model-created SQLite and the guarded migrated MariaDB.
# Completed slots persist for 30 days, detecting same-count upsert/delete ABA.
# Deleting catalogs and unknown slots remain busy even without active jobs.
# No timestamp is assumed to exist: jobs have lease_fence/attempts and lifecycle
# timestamps, not updated_at. Never select staged bytes, JSON content or errors.
WATERMARK_ROWS = {
    'head': ('rag_alembic_version', ('version_num',), ('version_num',)),
    'slot': ('rag_writer_slots', ('token', 'state', 'generation'), ('token',)),
    'tuple': ('rag_tuple_catalog', ('site', 'tuple_tag', 'generation', 'catalog_version', 'state', 'fence'), ('site', 'tuple_tag')),
    'delete': ('rag_library_tombstones', ('site', 'resource_id', 'generation', 'catalog_version', 'state', 'journal_digest'), ('site', 'resource_id')),
    'job': ('rag_library_jobs', ('id', 'job_key', 'kind', 'state', 'lease_fence', 'attempts', 'max_attempts',
                              'lease_expires_at', 'available_at', 'created_at', 'completed_at',
                              'resource_id', 'version_id', 'v2_catalog_version', 'v2_generation', 'v2_digest',
                              'v2_part_no', 'v2_expires_at'), ('id',)),
}
# Validate identifiers against live metadata *before* executing the fence SQL.
# Missing fields get a fixed, actionable refusal rather than leaking a DB error.
WATERMARK_SCHEMA_SQL = ("SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() AND table_name IN ("
                        + ', '.join("'" + table + "'" for table, _, _ in WATERMARK_ROWS.values())
                        + ") ORDER BY table_name, ordinal_position;\n").encode()
WATERMARK_SQL = ("""SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION WITH CONSISTENT SNAPSHOT;
SELECT 'engine', table_name, engine FROM information_schema.tables
 WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' ORDER BY table_name;
SELECT 'busy', (SELECT COUNT(*) FROM rag_writer_slots WHERE state <> 'completed')
 + (SELECT COUNT(*) FROM rag_tuple_catalog WHERE state NOT IN ('active', 'purged'))
 + (SELECT COUNT(*) FROM rag_library_jobs WHERE state IN ('extracting', 'indexing'));
""" + ''.join("SELECT '" + label + "', " + ', '.join(columns) + ' FROM ' + table
              + ' ORDER BY ' + ', '.join(order) + ';\n'
              for label, (table, columns, order) in WATERMARK_ROWS.items()) + 'COMMIT;\n').encode()


def watermark_schema(env):
    present = {tuple(line.split(b'\t')) for line in helper(env, 'mariadb_query', input=WATERMARK_SCHEMA_SQL).splitlines()}
    for table, columns, _ in WATERMARK_ROWS.values():
        for column in columns:
            if (table.encode(), column.encode()) not in present:
                # Only tool-owned identifiers enter this message, never DB text.
                raise dr.Refused('online_schema_incompatible: missing ' + table + '.' + column
                                 + '; keep the daily fallback; verify actual migrations and restore a complete '
                                 'current schema before retrying; never stamp the head or skip the fence')


def watermark(env):
    watermark_schema(env)
    raw = helper(env, 'mariadb_query', input=WATERMARK_SQL)
    rows = [line.split(b'\t') for line in raw.splitlines()]
    if [row[1:] for row in rows if row[0] == b'head'] != [[dr.SCHEMA_REVISION.encode()]]:
        raise dr.Refused('online_schema_incompatible: migrate the RAG schema before online capture')
    engines = [row for row in rows if row[0] == b'engine']
    if not engines or any(row[2] != b'InnoDB' for row in engines):
        raise dr.Refused('online_engine_incompatible: transactional InnoDB tables are required')
    if [row[1:] for row in rows if row[0] == b'busy'] != [[b'0']]:
        raise CaptureChanged('online_writers_busy: resolve unknown slots or retry after indexing/purge completes')
    return hashlib.sha256(raw).hexdigest()


class CaptureChanged(dr.Refused):
    """An optimistic capture may retry; validation/authentication failures may not."""


def archive_listing(archive, listing):
    """Reject all links, traversal, special files, duplicate names and log no paths."""
    rows = {}
    with tarfile.open(archive, 'r:gz') as stream:
        for member in stream:
            path = Path(member.name)
            if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                raise dr.Refused('online_archive_unsafe: remove links/special files from captured state')
            if member.isfile():
                name = path.as_posix()
                if '\n' in name or '\r' in name or name in rows:
                    raise dr.Refused('online_archive_unsafe: duplicate or unrepresentable file name')
                with stream.extractfile(member) as source:
                    rows[name] = hashlib.file_digest(source, 'sha256').hexdigest()
    listing.write_text(''.join(digest + '  ' + name + '\n' for name, digest in sorted(rows.items())))
    return len(rows)


def capture_volume(env, backup, key, volume, *, required=False):
    present = helper(env, 'if volume_exists "$1"; then printf yes; fi', volume) == b'yes'
    if not present:
        if required:
            raise dr.Refused('online_volume_missing: provision every configured data volume before capture')
        return {'volume': volume, 'present': False}
    archive, listing = backup / ('volumes/' + key + '.tar.gz'), backup / ('volumes/' + key + '.sha256')
    before = backup.parent / (key + '.before')
    after = backup.parent / (key + '.after')
    helper(env, 'volume_listing "$1"', volume, output=before)
    helper(env, 'volume_tar_to_stdout "$1"', volume, output=archive)
    files = archive_listing(archive, listing)
    helper(env, 'volume_listing "$1"', volume, output=after)
    # Content, not just mtime/size or point counts. Shell helper normalizes ./.
    try:
        helper(env, 'py compare-listings "$1" "$2"; py compare-listings "$1" "$3"', listing, before, after)
    except dr.Refused:
        raise CaptureChanged('online_files_changed: retry the complete checkpoint') from None
    return {'volume': volume, 'present': True, 'file': archive.relative_to(backup).as_posix(),
            'listing': listing.relative_to(backup).as_posix(), 'files': files}


def snapshot_collections(env, backup):
    names = sorted(item['name'] for item in json.loads(helper(env, 'qdrant_api GET /collections'))['result']['collections'])
    collections = {}
    for name in names:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', name):
            raise dr.Refused('online_collection_name_invalid')
        before = int(helper(env, 'qdrant_count "$1"', name))
        info = json.loads(helper(env, 'qdrant_api POST "$1" ""', '/collections/' + name + '/snapshots?wait=true'))['result']
        snapshot = info['name']
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+\.snapshot', snapshot):
            raise dr.Refused('online_snapshot_name_invalid')
        try:
            target = backup / ('qdrant/' + name + '.snapshot')
            helper(env, 'dc exec -T "$QDRANT_SERVICE" bash -c "$QDRANT_READ_SNAPSHOT_SCRIPT" read-snapshot "$1" "$2"', name, snapshot, output=target)
            digest = dr.digest_file(target)
            if info.get('checksum') and info['checksum'] != digest:
                raise dr.Refused('online_snapshot_checksum_mismatch: retry with healthy snapshot storage')
            if before != int(helper(env, 'qdrant_count "$1"', name)):
                raise CaptureChanged('online_index_changed: retry the complete checkpoint')
            collections[name] = {'file': 'qdrant/' + name + '.snapshot', 'sha256': digest, 'points': before}
        finally:
            helper(env, 'qdrant_api DELETE "$1"', '/collections/' + name + '/snapshots/' + snapshot + '?wait=true')
    after = sorted(item['name'] for item in json.loads(helper(env, 'qdrant_api GET /collections'))['result']['collections'])
    if names != after:
        raise CaptureChanged('online_collections_changed: retry the complete checkpoint')
    return {'collections': collections}


def capture_online(env, backup, state):
    """A nonblocking optimistic cross-store checkpoint, never a writer pause.

    Unchanged durable slots/catalog/job fences enclose the MVCC dump and index
    snapshots. SQL-only chat/outbox writes may proceed. Any indexing, purge,
    file/journal mutation invalidates the *whole* attempt, including its dump.
    """
    before = watermark(env)
    journal = dr.journal_state(state)
    if {p.name for p in state.iterdir()} - {'tombstones.jsonl', 'readers-ready.json', 'online-fence.json'}:
        raise dr.Refused('online_state_unrecognized: classify additional state/journals before capture; never omit them')
    marker = {'format': ONLINE_FORMAT, 'token': secrets.token_hex(32), 'writer_sha256': before, **journal}
    marker_path = state / 'online-fence.json'
    dr.atomic_json(marker_path, marker)  # Observation marker; never revokes live readiness.
    for name in ('qdrant', 'volumes', 'state'):
        (backup / name).mkdir(mode=0o700)
    private_copy(state / 'tombstones.jsonl', backup / 'state/tombstones.jsonl')
    private_copy(marker_path, backup / 'state/online-fence.json')
    helper(env, 'mariadb_run "$MARIADB_DUMP_SCRIPT" | gzip -c', output=backup / 'mariadb.sql.gz')
    summary = json.loads(helper(env, 'py dump-summary "$1" "$ALEMBIC_VERSION_TABLE"', backup / 'mariadb.sql.gz'))
    if summary['alembic_heads'] != [dr.SCHEMA_REVISION]:
        raise dr.Refused('online_dump_schema_changed: hold the deployment coordination lock for migrations')
    volumes = {key: capture_volume(env, backup, key, helper(env, 'printf "%s" "' + variable + '"').decode(), required=True)
               for key, variable in (('library-originals', '$RAG_ORIGINALS_VOLUME'), ('lms-sync-reports', '$RAG_LMS_REPORTS_VOLUME'))}
    extra = {key: capture_volume(env, backup, key, env.get(variable, 'rag-assistant-' + key), required=True)
             for key, variable in (('sandbox-input', 'RAG_SANDBOX_INPUT_VOLUME'), ('sandbox-output', 'RAG_SANDBOX_OUTPUT_VOLUME'))}
    qdrant = snapshot_collections(env, backup)
    for key, info in {**volumes, **extra}.items():
        if info['present']:
            current = backup.parent / (key + '.final')
            helper(env, 'volume_listing "$1"', info['volume'], output=current)
            try:
                helper(env, 'py compare-listings "$1" "$2"', backup / info['listing'], current)
            except dr.Refused:
                raise CaptureChanged('online_files_changed: retry the complete checkpoint') from None
    if (before != watermark(env) or journal != dr.journal_state(state)
            or dr.private_file(state / 'tombstones.jsonl') != (backup / 'state/tombstones.jsonl').read_bytes()
            or json.loads(dr.private_file(marker_path)) != marker):
        raise CaptureChanged('online_fence_changed: retry the complete checkpoint; never reuse partial components')
    return {'format': ONLINE_BACKUP_FORMAT, 'created_at': backup.name, 'writers_stopped': False,
            'consistency': 'online-ledger-fenced', 'mariadb': {'file': 'mariadb.sql.gz', 'database': 'rag_assistant',
                'alembic_version_table': 'rag_alembic_version', **summary}, 'qdrant': qdrant, 'volumes': volumes,
            'online': {'format': ONLINE_FORMAT, 'fence': marker, 'volumes': extra}}


def online_backup(*, min_free_mb=61440, attempts=3):
    env = dict(os.environ)
    root = Path(env.get('RAG_BACKUP_DIR', str(Path(env.get('RAG_ROOT', '/opt/rag-assistant')) / 'backups')))
    state = Path(env['RAG_DR_STATE_DIR'])
    scratch = Path(env['RAG_DR_SCRATCH_DIR'])
    key = Path(env['RAG_BACKUP_KEY_FILE'])
    scratch_check(scratch, encrypted=env.get('RAG_DR_ENCRYPTED_SCRATCH') == '1', min_free_mb=0)
    dr.backup_key(key)
    if (state.resolve().is_relative_to(root.resolve()) or root.resolve().is_relative_to(state.resolve())
            or scratch.resolve().is_relative_to(root.resolve()) or root.resolve().is_relative_to(scratch.resolve())):
        raise dr.Refused('online_paths_overlap: keep journal and plaintext scratch outside encrypted backup storage')
    if not 1 <= attempts <= 10 or min_free_mb < 0:
        raise dr.Refused('online_limits_invalid')
    with dr.coordination_lock(root):
        reservation = 2048 if min_free_mb else 0
        if shutil.disk_usage(root).free < (min_free_mb + reservation) * 1024 * 1024:
            raise dr.Refused('backup_capacity: reserve 2 GiB output space above the configured disk floor')
        for attempt in range(attempts):
            with tempfile.TemporaryDirectory(prefix='rag-online-', dir=scratch) as directory:
                work = Path(directory)
                env['RAG_DR_HELPER_WORK_DIR'] = str(work)
                name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                backup = work / name
                backup.mkdir(mode=0o700)
                try:
                    manifest = capture_online(env, backup, state)
                except CaptureChanged:
                    if attempt + 1 == attempts:
                        raise
                    time.sleep(1)
                    continue
                (backup / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True))
                helper(env, 'py write-sums "$1"', backup)
                validate_contents(backup, env)
                final, partial = root / name, root / (name + '.partial')
                if final.exists() or partial.exists():
                    raise dr.Refused('backup_name_exists: inspect interrupted partials; retry with a fresh timestamp')
                try:
                    dr.seal(backup, partial, key)
                    with (partial / 'payload.enc').open('rb') as stream:
                        os.fsync(stream.fileno())
                    dr.sync_directory(partial)
                    if shutil.disk_usage(root).free < min_free_mb * 1024 * 1024:
                        raise dr.Refused('backup_capacity: encrypted output would breach the configured disk floor')
                    partial.rename(final)
                    dr.sync_directory(root)
                finally:
                    if partial.exists():
                        shutil.rmtree(partial)
                return final
    raise dr.Refused('online_capture_exhausted')


def script(name, *args, env=None):
    return dr.captured(['bash', str(TOOLS / name), *map(str, args)], env=env, timeout=1800)


def prune_backups():
    root = Path(os.environ.get('RAG_BACKUP_DIR', str(Path(os.environ.get('RAG_ROOT', '/opt/rag-assistant')) / 'backups')))
    with dr.coordination_lock(root):
        dr.prune(root, int(os.environ.get('RAG_BACKUP_KEEP', '96')), int(os.environ.get('RAG_BACKUP_RETENTION_DAYS', '30')))


def journal_backup(*, min_free_mb=61440):
    """Independently encrypted full journal checkpoint, never roll it back.

    Retaining one recent complete append-only journal preserves all earlier
    tombstones. Pruning archives never truncates the authoritative journal.
    """
    env = dict(os.environ)
    root, scratch, state = (Path(env[name]) for name in ('RAG_JOURNAL_BACKUP_DIR', 'RAG_DR_SCRATCH_DIR', 'RAG_DR_STATE_DIR'))
    key = Path(env['RAG_BACKUP_KEY_FILE'])
    scratch_check(scratch, encrypted=env.get('RAG_DR_ENCRYPTED_SCRATCH') == '1', min_free_mb=0)
    if root.resolve().is_relative_to(state.resolve()) or state.resolve().is_relative_to(root.resolve()):
        raise dr.Refused('journal_backup_paths_overlap')
    with dr.coordination_lock(root):
        try:
            if min_free_mb < 0 or shutil.disk_usage(root).free < (min_free_mb + (128 if min_free_mb else 0)) * 1024 * 1024:
                raise dr.Refused('journal_capacity: preserve the configured disk floor plus journal output reservation')
            for attempt in range(3):
                with tempfile.TemporaryDirectory(prefix='rag-journal-', dir=scratch) as directory:
                    work = Path(directory)
                    source = work / 'state'
                    source.mkdir(mode=0o700)
                    before = dr.journal_state(state)
                    private_copy(state / 'tombstones.jsonl', source / 'tombstones.jsonl')
                    if before != dr.journal_state(source) or before != dr.journal_state(state):
                        if attempt == 2:
                            raise dr.Refused('journal_changed: retry replication from the complete current journal')
                        continue
                    name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                    final, partial = root / name, root / (name + '.partial')
                    if final.exists() or partial.exists():
                        raise dr.Refused('journal_backup_exists: retry at a fresh timestamp')
                    try:
                        dr.seal(source, partial, key)
                        verified = work / 'verified'
                        dr.unseal(partial, verified, key)
                        if dr.journal_state(verified) != before:
                            raise dr.Refused('journal_backup_verification_failed')
                        if shutil.disk_usage(root).free < min_free_mb * 1024 * 1024:
                            raise dr.Refused('journal_capacity: encrypted output would breach the configured disk floor')
                        partial.rename(final)
                        dr.sync_directory(root)
                    finally:
                        if partial.exists():
                            shutil.rmtree(partial)
                    return {'status': 'JOURNAL_AUTHENTICATED_AND_VERIFIED', 'backup': name, **before}
        finally:
            dr.prune(root, int(env.get('RAG_JOURNAL_BACKUP_KEEP', '1440')))
    raise dr.Refused('journal_capture_exhausted')


def scheduled():
    """Prune even if backup, verification, or the scheduler's previous run failed."""
    try:
        backup = online_backup()
        verify_backup(backup)
        return {'status': 'BACKUP_AUTHENTICATED_AND_VERIFIED', 'backup': backup.name}
    finally:
        prune_backups()


def private_copy(source, target):
    target.write_bytes(dr.private_file(source))
    target.chmod(0o600)


def scratch_check(path, *, encrypted=False, min_free_mb=2048):
    if min_free_mb < 0:
        raise dr.Refused('scratch_capacity_invalid')
    if path.is_symlink() or not path.is_dir() or path.stat().st_mode & 0o077:
        raise dr.Refused('scratch_unsafe: supply a private 0700 tmpfs/encrypted scratch directory')
    if shutil.disk_usage(path).free < min_free_mb * 1024 * 1024:
        raise dr.Refused('scratch_capacity: reserve enough RAM/encrypted disk for this complete recovery set')
    if not encrypted:
        mounts = Path('/proc/mounts')
        if not mounts.exists():
            raise dr.Refused('scratch_filesystem_unknown: use Linux tmpfs or explicitly attest --encrypted-scratch')
        candidates = [(Path(p), kind) for _, p, kind, *_ in (line.split() for line in mounts.read_text().splitlines())
                      if path.resolve().is_relative_to(Path(p))]
        if not candidates or max(candidates, key=lambda item: len(str(item[0])))[1] != 'tmpfs':
            raise dr.Refused('scratch_not_tmpfs: provision tmpfs or explicitly attest --encrypted-scratch')


def make_config(work, args, project):
    """The only hosts reachable by app are the two disposable datastores."""
    for name in ('state', 'originals', 'reports', 'input', 'output', 'config'):
        (work / name).mkdir(mode=0o700)
    private_copy(args.journal, work / 'state/tombstones.jsonl')
    for source, name in ((args.pins, 'pins.json'), (args.retrieval_pins, 'retrieval.json'),
                         (args.text_keyring, 'text.keyring'), (args.parts_keyring, 'parts.keyring'),
                         (args.result_keyring, 'result.keyring')):
        private_copy(source, work / 'config' / name)
    root_password, password, qdrant_key = (secrets.token_hex(32) for _ in range(3))
    (work / 'config/qdrant.key').write_text(qdrant_key)
    (work / 'config/retrieval-token').write_text(secrets.token_hex(32))
    for name in ('qdrant.key', 'retrieval-token'):
        (work / 'config' / name).chmod(0o600)
    (work / 'root-password').write_text(root_password)
    (work / 'app-password').write_text(password)
    (work / 'database.env').write_text('DATABASE_URL=mysql+pymysql://rag:' + password + '@mariadb-rag/rag_assistant\n')
    (work / 'qdrant.env').write_text('QDRANT__SERVICE__API_KEY=' + qdrant_key + '\n')
    for path in work.iterdir():
        if path.is_file():
            path.chmod(0o600)
    def bind(source, target, read_only=True):
        return {'type': 'bind', 'source': str(source), 'target': target, 'read_only': read_only,
                'bind': {'create_host_path': False}}
    limits = {'cpus': .5, 'mem_limit': '768m', 'memswap_limit': '768m', 'pids_limit': 128,
              'restart': 'no', 'pull_policy': 'never', 'logging': {'driver': 'none'},
              'read_only': True, 'cap_drop': ['ALL'],
              'security_opt': ['no-new-privileges:true'], 'networks': ['isolated']}
    db = {**limits, 'image': args.db_image, 'user': '999:999',
          'environment': {'MARIADB_DATABASE': 'rag_assistant', 'MARIADB_USER': 'rag',
                          'MARIADB_PASSWORD_FILE': '/run/secrets/app-password', 'MARIADB_ROOT_PASSWORD_FILE': '/run/secrets/mariadb_root_password'},
          'tmpfs': ['/var/lib/mysql:rw,nosuid,size=768m,uid=999,gid=999', '/run/mysqld:rw,nosuid,uid=999,gid=999', '/tmp:rw,noexec,nosuid,size=64m'],
          'volumes': [bind(work / 'root-password', '/run/secrets/mariadb_root_password'), bind(work / 'app-password', '/run/secrets/app-password')]}
    # MariaDB UID can read its scratch-only passwords; no real credentials copied.
    for name in ('root-password', 'app-password'):
        os.chown(work / name, 999, 999)
    qdrant = {**limits, 'image': args.qdrant_image, 'env_file': [str(work / 'qdrant.env')],
              'tmpfs': ['/qdrant/storage:rw,nosuid,size=768m', '/qdrant/snapshots:rw,nosuid,size=768m', '/tmp:rw,noexec,nosuid,size=64m']}
    environment = {'DATABASE_CONNECTION_MODE': 'direct', 'RAG_RUN_MODE': 'library-worker', 'PYTHONPATH': '/app',
                   'ASSISTANT_PIN_MANIFEST_FILE': '/run/config/pins.json', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE': '/run/config/retrieval.json',
                   'RAVEN_LIBRARY_QDRANT_URL': 'http://qdrant:6333', 'RAVEN_LEGACY_PROJECTION_RETIRE': '1',
                   'RAVEN_LIBRARY_QDRANT_API_KEY_FILE': '/run/config/qdrant.key',
                   'RETRIEVAL_BASE_URL': json.loads(args.retrieval_pins.read_bytes())['approved_origin'],
                   'RETRIEVAL_TOKEN_FILE': '/run/config/retrieval-token',
                   'RAVEN_CHAT_SITE': args.site, 'ASSISTANT_TEXT_KEY_FILE': '/run/config/text.keyring',
                   'ASSISTANT_FILES_KEY_FILE': '/run/config/parts.keyring'}
    app = {**limits, 'image': args.app_image, 'user': '0:0', 'read_only': True, 'cap_drop': ['ALL'],
           'entrypoint': ['python'], 'env_file': [str(work / 'database.env')], 'environment': environment,
           'tmpfs': ['/tmp:rw,noexec,nosuid,size=64m'],
           'volumes': [bind(work / 'state', '/run/rag-dr'), bind(work / 'config', '/run/config'),
                       bind(ROOT / 'tools/production/reencrypt.py', '/run/reencrypt.py'),
                       bind(work / 'input', '/var/lib/rag-sandbox/input', False), bind(work / 'output', '/var/lib/rag-sandbox/output', False)]}
    if getattr(args, 'synthetic_tombstone', False):
        app['environment']['RAG_DR_SYNTHETIC_ISOLATED'] = '1'
        app['volumes'].append(bind(ROOT / 'infrastructure/production/dr.py', '/run/dr-synthetic.py'))
    return {'name': project, 'services': {'mariadb-rag': db, 'qdrant': qdrant, 'mediated-writer': app},
            'networks': {'isolated': {'internal': True, 'name': project + '-isolated'}}}


def helper(env, code, *args, input=None, output=None):
    # code is always a fixed tool-owned literal; values travel as positional args.
    # A per-invocation private response path prevents the DRH1 `set -u` failure
    # and cross-call clobbering. Never create it inside the checksummed rollback.
    scratch = env.get('RAG_DR_HELPER_WORK_DIR', env.get('RAG_DR_SCRATCH_DIR'))
    if not scratch:
        raise dr.Refused('helper_scratch_required: set a private RAG_DR_SCRATCH_DIR')
    with tempfile.TemporaryDirectory(prefix='.dr-helper-', dir=scratch) as directory:
        settings = {**env, 'QDRANT_RAW': str(Path(directory) / 'response')}
        prelude = 'source "$1"; shift; py() { python3 -c "$PY_HELPER" "$@" 2>/dev/null; }; '
        return dr.captured(['bash', '-Eeuo', 'pipefail', '-c', prelude + code, 'dr-helper', str(TOOLS / 'backup-lib.sh'), *map(str, args)],
                           env=settings, input=input, output=output)


def validate_online(backup, manifest, env):
    online = manifest.get('online')
    if online is None:
        return
    if (online.get('format') != ONLINE_FORMAT or manifest.get('consistency') != 'online-ledger-fenced'
            or manifest.get('writers_stopped') is not False or set(online.get('volumes', {})) != {'sandbox-input', 'sandbox-output'}):
        raise dr.Refused('online_manifest_invalid: use the complete supported online recovery set')
    fence = json.loads(dr.private_file(backup / 'state/online-fence.json'))
    if (fence != online.get('fence') or fence.get('format') != ONLINE_FORMAT
            or not re.fullmatch(r'[0-9a-f]{64}', fence.get('writer_sha256', ''))
            or any(fence.get(k) != v for k, v in dr.journal_state(backup / 'state').items())):
        raise dr.Refused('online_journal_fence_invalid: retry capture from the external journal')
    for key, info in online['volumes'].items():
        if (info.get('present') is not True or info.get('file') != 'volumes/' + key + '.tar.gz'
                or info.get('listing') != 'volumes/' + key + '.sha256'):
            raise dr.Refused('online_volume_manifest_invalid')
        actual = backup.parent / (key + '.verify')
        archive_listing(backup / info['file'], actual)
        helper(env, 'py compare-listings "$1" "$2"', backup / info['listing'], actual)


def verify_backup(backup):
    # Same CLI/authentication semantics for both manifest versions. Old shell
    # restore refuses /2 instead of silently omitting the sandbox/journal state.
    env = dict(os.environ)
    scratch = Path(env['RAG_DR_SCRATCH_DIR'])
    scratch_check(scratch, encrypted=env.get('RAG_DR_ENCRYPTED_SCRATCH') == '1', min_free_mb=0)
    with tempfile.TemporaryDirectory(prefix='rag-verify-', dir=scratch) as directory:
        work = Path(directory)
        env['RAG_DR_HELPER_WORK_DIR'] = str(work)
        target = work / backup.name
        dr.unseal(backup, target, Path(env['RAG_BACKUP_KEY_FILE']))
        validate_contents(target, env)


def validate_contents(backup, env):
    helper(env, 'py verify-sums "$1"', backup)
    manifest = json.loads((backup / 'manifest.json').read_bytes())
    if manifest.get('format') not in ('rag-assistant-backup/1', ONLINE_BACKUP_FORMAT):
        raise dr.Refused('backup_format_unsupported')
    if (manifest['format'] == ONLINE_BACKUP_FORMAT) != ('online' in manifest):
        raise dr.Refused('online_manifest_missing: recover a complete online backup')
    helper(env, 'py check-manifest "$1/manifest.json" "$2" "$COLLECTION_NAME_RE"', backup, manifest['format'])
    summary = json.loads(helper(env, 'py dump-summary "$1/mariadb.sql.gz" "$ALEMBIC_VERSION_TABLE"', backup))
    if any(summary[name] != manifest['mariadb'][name] for name in ('tables', 'alembic_heads')):
        raise dr.Refused('backup_dump_manifest_mismatch')
    with gzip.open(backup / 'mariadb.sql.gz', 'rt') as stream:
        for line in stream:
            if re.match(r'^\s*(?:USE\b|(?:CREATE|DROP|ALTER)\s+DATABASE\b)', line, re.I):
                raise dr.Refused('backup_database_switch_refused')
    for volume in manifest['volumes'].values():
        if volume['present']:
            listing = backup / (Path(volume['listing']).name + '.verify')
            helper(env, 'py tar-listing "$1" "$2"; py compare-listings "$3" "$2"', backup / volume['file'], listing, backup / volume['listing'])
            listing.unlink()
    validate_online(backup, manifest, env)
    for info in manifest['qdrant']['collections'].values():
        if dr.digest_file(backup / info['file']) != info['sha256']:
            raise dr.Refused('snapshot_checksum_mismatch')
    return manifest


def load_contents(backup, manifest, env, work):
    helper(env, 'gzip -dc "$1" | mariadb_query', backup / 'mariadb.sql.gz')
    counts = helper(env, 'py count-sql "$1" | mariadb_query', backup / 'manifest.json')
    (work / 'counts.tsv').write_bytes(counts)
    helper(env, 'py compare-tables "$1" "$2"', backup / 'manifest.json', work / 'counts.tsv')
    heads = helper(env, 'mariadb_query', input=b'SELECT version_num FROM rag_alembic_version ORDER BY version_num;\n').decode().splitlines()
    if heads != manifest['mariadb']['alembic_heads']:
        raise dr.Refused('restored_schema_head_mismatch')
    for name, info in manifest['qdrant']['collections'].items():
        payload = (backup / info['file']).read_bytes()
        if hashlib.sha256(payload).hexdigest() != info['sha256']:
            raise dr.Refused('snapshot_checksum_mismatch')
        location = helper(env, 'dc exec -T qdrant bash -c "$QDRANT_WRITE_SNAPSHOT_SCRIPT" write-snapshot "$1"', name, input=payload).decode().strip()
        helper(env, 'qdrant_api PUT "$1" "$2"', '/collections/' + name + '/snapshots/recover?wait=true',
               json.dumps({'location': 'file://' + location, 'priority': 'snapshot', 'checksum': info['sha256']}))
        if int(helper(env, 'qdrant_count "$1"', name)) != info['points']:
            raise dr.Refused('restored_snapshot_count_mismatch')
    for name, target in (('library-originals', 'originals'), ('lms-sync-reports', 'reports')):
        volume = manifest['volumes'].get(name, {})
        if volume.get('present'):
            # tar-listing already rejects all links, traversal and special files.
            with tarfile.open(backup / volume['file'], 'r:gz') as archive:
                archive.extractall(work / target, filter='data')
            listing = work / (target + '.sha256')
            lines = [hashlib.sha256(p.read_bytes()).hexdigest() + '  ' + p.relative_to(work / target).as_posix()
                     for p in sorted((work / target).rglob('*')) if p.is_file()]
            listing.write_text('\n'.join(lines) + ('\n' if lines else ''))
            helper(env, 'py compare-listings "$1" "$2"', backup / volume['listing'], listing)
    if 'online' in manifest:
        for key, target in (('sandbox-input', 'input'), ('sandbox-output', 'output')):
            info = manifest['online']['volumes'][key]
            with tarfile.open(backup / info['file'], 'r:gz') as archive:
                archive.extractall(work / target, filter='data')
            actual = work / (key + '.restored')
            rows = [dr.digest_file(p) + '  ' + p.relative_to(work / target).as_posix()
                    for p in sorted((work / target).rglob('*')) if p.is_file()]
            actual.write_text('\n'.join(rows) + ('\n' if rows else ''))
            helper(env, 'py compare-listings "$1" "$2"', backup / info['listing'], actual)


def check_current_journal(backup, manifest, state):
    if 'online' in manifest:
        dr.journal_state(state)
        saved = dr.private_file(backup / 'state/tombstones.jsonl')
        if not dr.private_file(state / 'tombstones.jsonl').startswith(saved):
            raise dr.Refused('external_journal_not_extension: recover the complete current journal; never roll it back')


def wait_datastores(env, *, timeout=120):
    deadline = time.monotonic() + timeout
    stage = 'mariadb'
    while True:
        try:
            stage = 'mariadb'
            helper(env, 'mariadb_query', input=b'SELECT 1;\n')
            stage = 'qdrant'
            helper(env, 'qdrant_api GET /collections')
            return
        except dr.CommandFailed as error:
            if error.configuration:
                raise  # Deterministic helper defects must not become startup timeouts.
            if time.monotonic() >= deadline:
                raise dr.Refused('scratch_' + stage + '_unavailable: inspect isolated datastore readiness; no restore was attempted') from None
            time.sleep(1)


def restore_backup(backup):
    root = Path(os.environ.get('RAG_BACKUP_DIR', str(Path(os.environ.get('RAG_ROOT', '/opt/rag-assistant')) / 'backups')))
    with dr.coordination_lock(root):
        return _restore_backup(backup)


def _restore_backup(backup):
    """Online members require the Python path; legacy archives keep shell restore.

    Restore only into provisioned empty stores/volumes with all app services
    already stopped by the operator. This function never stops/starts services.
    A journal snapshot is comparison evidence, never replacement current state.
    """
    env = dict(os.environ)
    scratch = Path(env['RAG_DR_SCRATCH_DIR'])
    state = Path(env['RAG_DR_STATE_DIR'])
    scratch_check(scratch, encrypted=env.get('RAG_DR_ENCRYPTED_SCRATCH') == '1', min_free_mb=0)
    root = Path(env.get('RAG_BACKUP_DIR', str(Path(env.get('RAG_ROOT', '/opt/rag-assistant')) / 'backups')))
    if state.resolve().is_relative_to(backup.resolve()) or state.resolve().is_relative_to(root.resolve()):
        raise dr.Refused('external_journal_path_invalid')
    with tempfile.TemporaryDirectory(prefix='rag-restore-online-', dir=scratch) as directory:
        work = Path(directory)
        env['RAG_DR_HELPER_WORK_DIR'] = str(work)
        source = work / backup.name
        dr.unseal(backup, source, Path(env['RAG_BACKUP_KEY_FILE']))
        manifest = validate_contents(source, env)
        if 'online' not in manifest:
            script('restore.sh', backup)
            return
        if helper(env, 'running_writers').strip():
            raise dr.Refused('readers_running: stop all application readers/writers before restore')
        check_current_journal(source, manifest, state)
        if int(helper(env, 'mariadb_query', input=b'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE();\n')):
            raise dr.Refused('restore_target_not_empty: provision isolated empty stores; keep current journal')
        if json.loads(helper(env, 'qdrant_api GET /collections'))['result']['collections']:
            raise dr.Refused('restore_target_not_empty: provision isolated empty Qdrant')
        targets = {
            'library-originals': helper(env, 'printf "%s" "$RAG_ORIGINALS_VOLUME"').decode(),
            'lms-sync-reports': helper(env, 'printf "%s" "$RAG_LMS_REPORTS_VOLUME"').decode(),
            'sandbox-input': env.get('RAG_SANDBOX_INPUT_VOLUME', 'rag-assistant-sandbox-input'),
            'sandbox-output': env.get('RAG_SANDBOX_OUTPUT_VOLUME', 'rag-assistant-sandbox-output'),
        }
        infos = {**manifest['volumes'], **manifest['online']['volumes']}
        for key, info in infos.items():
            if info['present'] and helper(env, 'volume_exists "$1"; if volume_has_regular_files "$1"; then printf occupied; fi', targets[key]).strip():
                raise dr.Refused('restore_volume_not_empty: provision empty recovery volumes; never overwrite live files')
        dr.fence(state)
        for name in ('originals', 'reports', 'input', 'output'):
            (work / name).mkdir(mode=0o700)
        load_contents(source, manifest, env, work)
        for key, info in infos.items():
            if info['present']:
                helper(env, 'volume_untar_from_stdin "$1" < "$2"', targets[key], source / info['file'])
                listing = work / (key + '.volume-restore')
                helper(env, 'volume_listing "$1"', targets[key], output=listing)
                helper(env, 'py compare-listings "$1" "$2"', source / info['listing'], listing)
        run = [*dr.compose_command(), 'run', '--rm', '--no-deps', '--entrypoint', 'python',
               '--volume', str(TOOLS / 'reencrypt.py') + ':/run/reencrypt.py:ro', 'mediated-writer']
        dr.captured([*run, '-m', 'alembic', 'upgrade', 'head'])
        # Recovery rings must be explicitly mounted by the operator's recovery
        # compose, never inferred from old runtime writer projections.
        rotation = ['/run/reencrypt.py', '--text-keyring', '/run/config/text-recovery.keyring',
                    '--parts-keyring', '/run/config/parts-recovery.keyring', '--result-keyring', '/run/config/result-recovery.keyring']
        for option in ('--recover-online-jobs', None, '--apply', '--verify-only'):
            dr.captured([*run, *rotation, *([option] if option else [])])
        receipt = work / 'receipt.json'
        receipt.write_bytes(dr.captured([*run, '-m', 'scr.integrations.library_writer', '--restore-reconcile', '--journal', '/run/rag-dr/tombstones.jsonl']))
        receipt.chmod(0o600)
        dr.approve(state, receipt)


def image_preflight(image):
    """Execute the migration environment/imports without DB, secrets or network.

    `alembic heads` only reads revision scripts; it never imports env.py. Use
    an empty current-head SQL interval to exercise that real environment while
    avoiding historical DDL and all datastore connections. The host needs only
    stdlib; application dependencies belong to the reviewed image.
    """
    probe = """
import contextlib
import io
import os
import runpy
from alembic import command
from alembic.config import Config
os.environ['DATABASE_CONNECTION_MODE'] = 'direct'
os.environ['DATABASE_URL'] = 'mysql+pymysql://preflight:unused@unreachable.invalid/preflight'
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    runpy.run_path('/run/reencrypt.py', run_name='dr_import_preflight')
    import scr.integrations.library_writer
    command.upgrade(Config('/app/alembic.ini'), '""" + dr.SCHEMA_REVISION + ':' + dr.SCHEMA_REVISION + """', sql=True)
print('DR_IMAGE_PREFLIGHT_OK')
"""
    try:
        output = dr.captured(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none',
                              '--read-only', '--user', '0:0', '--cap-drop', 'ALL',
                              '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m', '--security-opt', 'no-new-privileges:true',
                              '--log-driver', 'none', '--memory', '768m', '--memory-swap', '768m',
                              '--cpus', '0.5', '--pids-limit', '128', '--workdir', '/app',
                              '--env', 'PYTHONPATH=/app', '--env', 'PYTHONDONTWRITEBYTECODE=1',
                              '--volume', str(TOOLS / 'reencrypt.py') + ':/run/reencrypt.py:ro',
                              '--entrypoint', 'python', image, '-c', probe])
        if output.strip() != b'DR_IMAGE_PREFLIGHT_OK':
            raise dr.Refused('image_preflight_invalid')
    except (dr.Refused, OSError, subprocess.TimeoutExpired):
        raise dr.Refused('dr_image_preflight_failed: keep fenced; use a rebuilt reviewed DR-capable app image '
                         'with traversable public code including /app/scr/DB/config.py (case-sensitive), '
                         '/app/alembic/env.py and recovery dependencies under UID 0 with all capabilities dropped; '
                         'host PYTHONPATH or host pip installs cannot repair the image') from None


def drill(args):
    if not dr.NAME.fullmatch(args.backup.name) or args.journal.resolve().is_relative_to(args.backup.resolve()):
        raise dr.Refused('backup_or_journal_path_invalid: journal must be current and outside the rollback set')
    image_preflight(args.app_image)
    scratch_check(args.scratch, encrypted=args.encrypted_scratch, min_free_mb=args.min_free_mb)
    project = 'rag-dr-' + secrets.token_hex(8)
    work = Path(tempfile.mkdtemp(prefix=project + '-', dir=args.scratch))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('RAG_', 'ASSISTANT_', 'DATABASE_', 'COMPOSE_'))}
    env.update(RAG_COMPOSE_PROJECT=project, RAG_COMPOSE_FILE=str(work / 'compose.json'), RAG_ROOT=str(work),
               RAG_ENV_FILE='', RAG_RELEASE_ENV='', RAG_DR_STATE_DIR=str(work / 'state'), RAG_BACKUP_DIR=str(work / 'backups'),
               RAG_DR_HELPER_WORK_DIR=str(work))
    command = ['docker', 'compose', '-p', project, '-f', str(work / 'compose.json')]
    started = False
    result = None
    def interrupted(_signum, _frame):
        raise dr.Refused('drill_interrupted: cleanup required')
    handlers = {s: signal.signal(s, interrupted) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        config = make_config(work, args, project)
        (work / 'compose.json').write_text(json.dumps(config))
        backup = work / args.backup.name
        if args.legacy:
            shutil.copytree(args.backup, backup, symlinks=True)
        else:
            dr.unseal(args.backup, backup, args.backup_key)
        manifest = validate_contents(backup, env)
        check_current_journal(backup, manifest, work / 'state')
        dr.fence(work / 'state')
        started = True
        dr.captured([*command, 'up', '-d', '--no-build', '--pull', 'never', 'mariadb-rag', 'qdrant'])
        wait_datastores(env)
        load_contents(backup, manifest, env, work)
        run = [*command, 'run', '--rm', '--no-deps', 'mediated-writer']
        # Explicit schema upgrade of scratch only, before AES tool inspection.
        dr.captured([*run, '-m', 'alembic', 'upgrade', 'head'])
        rotation = ['/run/reencrypt.py', '--text-keyring', '/run/config/text.keyring', '--parts-keyring', '/run/config/parts.keyring',
                    '--result-keyring', '/run/config/result.keyring']
        recovered = None
        if 'online' in manifest:
            recovered = json.loads(dr.captured([*run, *rotation, '--recover-online-jobs']))
        dry_run = json.loads(dr.captured([*run, *rotation]))
        applied = json.loads(dr.captured([*run, *rotation, '--apply']))
        verified = json.loads(dr.captured([*run, *rotation, '--verify-only']))
        # The real replay command still owns vector/text deletion readback.
        receipt = json.loads(dr.captured([*run, '-m', 'scr.integrations.library_writer', '--restore-reconcile', '--journal', '/run/rag-dr/tombstones.jsonl']))
        receipt_path = work / 'receipt.json'
        receipt_path.write_text(json.dumps(receipt))
        receipt_path.chmod(0o600)
        if dr.private_file(args.journal) != (work / 'state/tombstones.jsonl').read_bytes():
            raise dr.Refused('external_journal_changed: repeat drill with the latest replicated journal')
        old_env = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(env)
            dr.approve(work / 'state', receipt_path)
            runtime_guard.check(work / 'state')
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        real_later_delete = receipt['sequence'] > manifest.get('online', {}).get('fence', {}).get('sequence', 0)
        synthetic = None
        if getattr(args, 'synthetic_tombstone', False) and receipt['sequence'] == 0:
            probe = "import json, runpy; print(json.dumps(runpy.run_path('/run/dr-synthetic.py')['run_synthetic_tombstone']()))"
            synthetic = json.loads(dr.captured([*run, '-c', probe]))
            if any(synthetic.get(key) is not True for key in ('proven', 'sql_verified', 'vault_projection_verified', 'qdrant_verified', 'unrelated_unchanged')):
                raise dr.Refused('synthetic_tombstone_proof_invalid')
            if dr.private_file(args.journal) != (work / 'state/tombstones.jsonl').read_bytes():
                raise dr.Refused('external_journal_changed: repeat drill')
        result = {'status': 'ISOLATED_RESTORE_MIGRATE_VERIFY_COMPLETE', 'legacy_diagnostic': args.legacy,
                  'dry_run': dry_run, 'applied': applied, 'verified': verified, 'tombstones': receipt['sequence'], 'recovered_jobs': recovered,
                  'synthetic_tombstone': synthetic,
                  'later_delete_proof': 'real-journal' if real_later_delete else 'synthetic' if synthetic else None,
                  'recovery_proven': bool(not args.legacy and verified['ciphertext_coverage']
                                          and (real_later_delete or synthetic is not None))}
    finally:
        for signum in handlers:
            signal.signal(signum, signal.SIG_IGN)
        try:
            if started:
                dr.captured([*command, 'down', '--volumes', '--remove-orphans'], timeout=120)
                if dr.captured(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).strip():
                    raise dr.Refused('scratch_cleanup_incomplete: remove only the reported isolated drill project')
                if dr.captured(['docker', 'network', 'ls', '-q', '--filter', 'label=com.docker.compose.project=' + project]).strip():
                    raise dr.Refused('scratch_network_cleanup_incomplete')
            shutil.rmtree(work)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
    return {**result, 'destroyed': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('scheduled', help='online backup + authenticated verify, always prune on failure')
    sub.add_parser('prune', help='independent bounded retention, including during capture failures')
    child = sub.add_parser('journal', help='independent encrypted full-journal checkpoint for off-host replication')
    child.add_argument('--min-free-mb', type=int, default=61440)
    child = sub.add_parser('backup', help='online snapshot with bounded optimistic retries; never stops services')
    child.add_argument('--min-free-mb', type=int, default=61440)
    child.add_argument('--attempts', type=int, default=3)
    child = sub.add_parser('offline-backup', help='explicit maintenance backup: stops five services')
    child.add_argument('--keep', type=int)
    child.add_argument('--label')
    child.add_argument('--min-free-mb', type=int)
    child.add_argument('--prune-only', action='store_true')
    child.add_argument('--stop-writers', action='store_true')
    for action in ('verify', 'restore'):
        child = sub.add_parser(action)
        child.add_argument('arguments', nargs=argparse.REMAINDER)
    child = sub.add_parser('drill', help='isolated restore + schema/AES migrate + reconcile + verify + destroy')
    for name in ('backup', 'backup-key', 'journal', 'pins', 'retrieval-pins', 'text-keyring', 'parts-keyring', 'result-keyring', 'scratch'):
        child.add_argument('--' + name, type=Path, required=True)
    for name in ('app-image', 'db-image', 'qdrant-image', 'site'):
        child.add_argument('--' + name, required=True)
    child.add_argument('--synthetic-tombstone', action='store_true', help='prove later-delete replay using a scratch-only incremental fixture when the real journal is empty')
    child.add_argument('--legacy', action='store_true', help='plaintext legacy diagnostic ONLY; never counts as current recovery proof')
    child.add_argument('--encrypted-scratch', action='store_true', help='operator attests encrypted/no-swap scratch when not tmpfs')
    child.add_argument('--min-free-mb', type=int, default=2048)
    args = parser.parse_args(argv)
    previous_mask = os.umask(0o077)
    def interrupted(_signum, _frame):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)
        raise dr.Refused('dr_operation_interrupted: partial capture discarded; retry with private scratch')
    handlers = {s: signal.signal(s, interrupted) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        if args.action == 'scheduled':
            result = scheduled()
        elif args.action == 'prune':
            prune_backups()
            result = {'status': 'PRUNE_COMPLETE'}
        elif args.action == 'journal':
            result = journal_backup(min_free_mb=args.min_free_mb)
        elif args.action == 'backup':
            backup = online_backup(min_free_mb=args.min_free_mb, attempts=args.attempts)
            result = {'status': 'BACKUP_COMPLETE', 'backup': backup.name}
        elif args.action == 'drill':
            result = drill(args)
        elif args.action in ('verify', 'restore'):
            if len(args.arguments) != 1:
                raise dr.Refused('backup_path_required: supply one complete encrypted recovery point')
            backup = Path(args.arguments[0])
            if not dr.NAME.fullmatch(backup.name):
                raise dr.Refused('backup_name_invalid')
            (verify_backup if args.action == 'verify' else restore_backup)(backup)
            result = {'status': args.action.upper() + '_COMPLETE'}
        else:
            options = [value for name in ('keep', 'label', 'min_free_mb') if getattr(args, name) is not None
                       for value in ('--' + name.replace('_', '-'), str(getattr(args, name)))]
            options += ['--' + name.replace('_', '-') for name in ('prune_only', 'stop_writers') if getattr(args, name)]
            output = script('backup.sh', *options)
            result = {'status': 'OFFLINE_BACKUP_COMPLETE', 'backup': Path(output.decode().strip().splitlines()[-1]).name}
        print(json.dumps(result, sort_keys=True))
        return 0
    except dr.Refused as error:
        print(json.dumps({'status': 'REFUSED', 'reason': str(error)}), file=sys.stderr)
    except Exception:  # noqa: BLE001 -- provider errors never become credential/content logs
        print(json.dumps({'status': 'REFUSED', 'reason': 'dr_operation_failed; readers stay fenced'}), file=sys.stderr)
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        os.umask(previous_mask)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
