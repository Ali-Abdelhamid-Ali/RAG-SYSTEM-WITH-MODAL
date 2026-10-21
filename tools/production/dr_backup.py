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
import sys
import tempfile
import time
from pathlib import Path

from infrastructure.production import dr, runtime_guard

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / 'tools/production'


def script(name, *args, env=None):
    return dr.captured(['bash', str(TOOLS / name), *map(str, args)], env=env, timeout=1800)


def scheduled():
    """Prune even if backup, verification, or the scheduler's previous run failed."""
    try:
        output = script('backup.sh')
        backup = Path(output.decode().strip().splitlines()[-1])
        script('restore.sh', '--verify-only', backup)
        return {'status': 'BACKUP_AUTHENTICATED_AND_VERIFIED', 'backup': backup.name}
    finally:
        script('backup.sh', '--prune-only')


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
    return {'name': project, 'services': {'mariadb-rag': db, 'qdrant': qdrant, 'mediated-writer': app},
            'networks': {'isolated': {'internal': True, 'name': project + '-isolated'}}}


def helper(env, code, *args, input=None):
    # code is always a fixed tool-owned literal; values travel as positional args.
    return dr.captured(['bash', '-Eeuo', 'pipefail', '-c', 'source "$1"; shift; ' + code, 'dr-helper', str(TOOLS / 'backup-lib.sh'), *map(str, args)],
                       env=env, input=input)


def validate_contents(backup, env):
    helper(env, 'py verify-sums "$1"; py check-manifest "$1/manifest.json" "$BACKUP_FORMAT" "$COLLECTION_NAME_RE"', backup)
    manifest = json.loads((backup / 'manifest.json').read_bytes())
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
    return manifest


def load_contents(backup, manifest, env, work):
    helper(env, 'mariadb_query', input=gzip.decompress((backup / 'mariadb.sql.gz').read_bytes()))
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
            import tarfile  # noqa: PLC0415
            with tarfile.open(backup / volume['file'], 'r:gz') as archive:
                archive.extractall(work / target, filter='data')
            listing = work / (target + '.sha256')
            lines = [hashlib.sha256(p.read_bytes()).hexdigest() + '  ' + p.relative_to(work / target).as_posix()
                     for p in sorted((work / target).rglob('*')) if p.is_file()]
            listing.write_text('\n'.join(lines) + ('\n' if lines else ''))
            helper(env, 'py compare-listings "$1" "$2"', backup / volume['listing'], listing)


def drill(args):
    if not dr.NAME.fullmatch(args.backup.name) or args.journal.resolve().is_relative_to(args.backup.resolve()):
        raise dr.Refused('backup_or_journal_path_invalid: journal must be current and outside the rollback set')
    scratch_check(args.scratch, encrypted=args.encrypted_scratch, min_free_mb=args.min_free_mb)
    project = 'rag-dr-' + secrets.token_hex(8)
    work = Path(tempfile.mkdtemp(prefix=project + '-', dir=args.scratch))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('RAG_', 'ASSISTANT_', 'DATABASE_', 'COMPOSE_'))}
    env.update(RAG_COMPOSE_PROJECT=project, RAG_COMPOSE_FILE=str(work / 'compose.json'), RAG_ROOT=str(work),
               RAG_ENV_FILE='', RAG_RELEASE_ENV='', RAG_DR_STATE_DIR=str(work / 'state'), RAG_BACKUP_DIR=str(work / 'backups'))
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
        dr.fence(work / 'state')
        started = True
        dr.captured([*command, 'up', '-d', '--no-build', '--pull', 'never', 'mariadb-rag', 'qdrant'])
        deadline = time.monotonic() + 120
        while True:
            try:
                helper(env, 'mariadb_query', input=b'SELECT 1;\n')
                helper(env, 'qdrant_api GET /collections')
                break
            except dr.Refused:
                if time.monotonic() >= deadline:
                    raise dr.Refused('scratch_datastores_unavailable') from None
                time.sleep(1)
        load_contents(backup, manifest, env, work)
        run = [*command, 'run', '--rm', '--no-deps', 'mediated-writer']
        # Explicit schema upgrade of scratch only, before AES tool inspection.
        dr.captured([*run, '-m', 'alembic', 'upgrade', 'head'])
        rotation = ['/run/reencrypt.py', '--text-keyring', '/run/config/text.keyring', '--parts-keyring', '/run/config/parts.keyring',
                    '--result-keyring', '/run/config/result.keyring']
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
        result = {'status': 'ISOLATED_RESTORE_MIGRATE_VERIFY_COMPLETE', 'legacy_diagnostic': args.legacy,
                  'dry_run': dry_run, 'applied': applied, 'verified': verified, 'tombstones': receipt['sequence'],
                  'recovery_proven': bool(not args.legacy and verified['ciphertext_coverage'] and receipt['sequence'] > 0)}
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
    sub.add_parser('scheduled', help='backup + authenticated verify, always prune on failure')
    for action in ('backup', 'verify', 'restore'):
        child = sub.add_parser(action)
        child.add_argument('arguments', nargs=argparse.REMAINDER)
    child = sub.add_parser('drill', help='isolated restore + schema/AES migrate + reconcile + verify + destroy')
    for name in ('backup', 'backup-key', 'journal', 'pins', 'retrieval-pins', 'text-keyring', 'parts-keyring', 'result-keyring', 'scratch'):
        child.add_argument('--' + name, type=Path, required=True)
    for name in ('app-image', 'db-image', 'qdrant-image', 'site'):
        child.add_argument('--' + name, required=True)
    child.add_argument('--legacy', action='store_true', help='plaintext legacy diagnostic ONLY; never counts as current recovery proof')
    child.add_argument('--encrypted-scratch', action='store_true', help='operator attests encrypted/no-swap scratch when not tmpfs')
    child.add_argument('--min-free-mb', type=int, default=2048)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.action == 'scheduled':
            result = scheduled()
        elif args.action == 'drill':
            result = drill(args)
        else:
            output = script('backup.sh' if args.action == 'backup' else 'restore.sh',
                            *(['--verify-only'] if args.action == 'verify' else []), *args.arguments)
            result = {'status': args.action.upper() + '_COMPLETE'}
            if args.action == 'backup':
                result['backup'] = Path(output.decode().strip().splitlines()[-1]).name
        print(json.dumps(result, sort_keys=True))
        return 0
    except dr.Refused as error:
        print(json.dumps({'status': 'REFUSED', 'reason': str(error)}), file=sys.stderr)
    except Exception:  # noqa: BLE001 -- provider errors never become credential/content logs
        print(json.dumps({'status': 'REFUSED', 'reason': 'dr_operation_failed; readers stay fenced'}), file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
