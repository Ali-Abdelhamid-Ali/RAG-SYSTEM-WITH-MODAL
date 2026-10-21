#!/usr/bin/env python3
"""Encrypted backup envelope, bounded retention, and restore fencing (stdlib + openssl).

AES-256-CBC with random salt/PBKDF2 and encrypt-then-HMAC-SHA256. Verify MAC
before decrypting. Independent 64-byte random backup key, never in argv/logs.
Plaintext exists only in a private operator-provisioned encrypted/tmpfs scratch.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

FORMAT = b'RAG-DR/2\n'
NAME = re.compile(r'^[0-9]{8}T[0-9]{6}Z$')
SCHEMA_REVISION = '20261022_assistant_v2'
READINESS_FORMAT = 'RAG-READY/3'


class Refused(ValueError):
    """Only fixed, content-free operator instructions may cross the CLI boundary."""


class CommandFailed(Refused):
    def __init__(self, *, configuration=False):
        self.configuration = configuration
        super().__init__('helper_configuration_failed: check reviewed helper and private response directory' if configuration
                         else 'maintenance_command_failed: inspect private operator evidence; readers stay fenced')


@contextmanager
def coordination_lock(root: Path):
    """Use the same kernel lock as backup.sh; deployments must also hold it."""
    import fcntl  # noqa: PLC0415 -- Linux operators; no application import

    if root.is_symlink() or not root.is_dir():
        raise Refused('backup_root_unsafe: supply an existing private backup directory')
    descriptor = os.open(root / '.backup.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise Refused('backup_lock_unsafe: require a regular lock file')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('backup_deployment_lock_busy: retry after the current operation; never break the lock') from None
        yield
    finally:
        os.close(descriptor)


def atomic_json(path: Path, value):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.dr-')
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sync_directory(path: Path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def digest_file(path: Path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def compose_command():
    root = Path(os.environ.get('RAG_ROOT', '/opt/rag-assistant'))
    config = Path(os.environ.get('RAG_COMPOSE_FILE', root / 'current/infrastructure/production/compose.yml'))
    command = ['docker', 'compose', '-p', os.environ.get('RAG_COMPOSE_PROJECT', 'rag-assistant'), '--project-directory', str(config.parent)]
    for path in (os.environ.get('RAG_ENV_FILE', str(root / 'config/.env.production')),
                 os.environ.get('RAG_RELEASE_ENV', str(config.parent / 'release.env'))):
        if path:
            if not Path(path).is_file():
                if path == str(config.parent / 'release.env'):
                    continue
                raise Refused('compose_env_missing: supply the same RAG_ENV_FILE as backup/restore')
            command.extend(['--env-file', path])
    return [*command, '-f', str(config)]


def captured(command, *, input=None, timeout=300, env=None, output=None):
    if output is not None:
        with Path(output).open('xb') as stream:
            result = subprocess.run(command, input=input, stdout=stream, stderr=subprocess.PIPE, timeout=timeout, check=False, env=env)
    else:
        result = subprocess.run(command, input=input, capture_output=True, timeout=timeout, check=False, env=env)
    if result.returncode:
        # Provider output can contain DSNs, SQL binds, or restored content.
        configuration = any(marker in result.stderr for marker in (b'unbound variable', b'syntax error', b'command not found', b'Permission denied'))
        raise CommandFailed(configuration=configuration)
    return result.stdout or b''


def schema_check(connection):
    """Inspect before any ORM query, including for an empty legacy restore."""
    from sqlalchemy import inspect, text  # noqa: PLC0415 -- host envelope operations remain stdlib-only

    from scr.DB.models.assistant_v2 import Base  # noqa: PLC0415
    from scr.DB.models.rag_chat_job import RagChatJob  # noqa: F401,PLC0415
    from scr.DB.models.rag_library import RagLibraryJob  # noqa: F401,PLC0415

    names = ('rag_chat_jobs', 'rag_library_jobs', 'rag_checkpoint_requests', 'rag_stage_permits',
             'rag_result_outbox', 'rag_prompt_dependencies', 'rag_derivative_texts', 'rag_encrypted_chunks',
             'rag_library_tombstones', 'rag_tuple_catalog', 'rag_writer_slots')
    inspector = inspect(connection)
    if 'rag_alembic_version' not in inspector.get_table_names():
        raise Refused('schema_upgrade_required: keep fenced; run isolated alembic upgrade head before reencrypt/approve')
    heads = list(connection.execute(text('SELECT version_num FROM rag_alembic_version')).scalars())
    if heads != [SCHEMA_REVISION]:
        raise Refused('schema_upgrade_required: keep fenced; run isolated alembic upgrade head before reencrypt/approve')
    for name in names:
        if name not in inspector.get_table_names() or not set(Base.metadata.tables[name].columns.keys()).issubset({c['name'] for c in inspector.get_columns(name)}):
            raise Refused('schema_incompatible: restore a complete current schema; do not stamp the Alembic head')
        connection.execute(Base.metadata.tables[name].select().limit(0))
    return SCHEMA_REVISION


def drained_check(connection):
    from sqlalchemy import select  # noqa: PLC0415

    from scr.DB.models.library_v2 import WriterSlotRow  # noqa: PLC0415
    from scr.DB.models.rag_chat_job import RagChatJob  # noqa: PLC0415
    from scr.DB.models.rag_library import RagLibraryJob  # noqa: PLC0415

    conditions = ((WriterSlotRow, WriterSlotRow.state != 'completed'),
                  (RagLibraryJob, RagLibraryJob.state.in_(['extracting', 'indexing'])),
                  (RagChatJob, RagChatJob.state.in_(['running', 'claimed', 'retrieving', 'generating', 'processing', 'waiting', 'uncertain'])))
    for model, condition in conditions:
        if connection.execute(select(model).where(condition).limit(1)).first() is not None:
            raise Refused('producers_not_drained: fence and resolve stale/unknown writer slots and active jobs before retry')


def pin_check():
    from contracts.assistant_v2.models import VersionPins  # noqa: PLC0415
    from scr.stores.embeddings.local_retrieval import LocalPins  # noqa: PLC0415
    from scr.stores.library.tuple_schema import EmbeddingSchema  # noqa: PLC0415

    raw = {name: Path(os.environ[name]).read_bytes() for name in ('ASSISTANT_PIN_MANIFEST_FILE', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE')}
    pins = VersionPins.model_validate(json.loads(raw['ASSISTANT_PIN_MANIFEST_FILE'])['pins'])
    config = json.loads(raw['ASSISTANT_RETRIEVAL_MANIFEST_FILE'])
    embedding, reranker = (LocalPins(**config[name]) for name in ('embedding', 'reranker'))
    schema = EmbeddingSchema(embedding.model_digest, embedding.tokenizer_digest, embedding.normalization, embedding.dimension)
    if embedding.model_digest != pins.embedding_digest or reranker.model_digest != pins.reranker_digest or schema not in [EmbeddingSchema(**s) for s in config['index_schemas']]:
        raise Refused('pins_incompatible: install matching approved assistant/retrieval manifests and index schema registry')
    return {name: hashlib.sha256(value).hexdigest() for name, value in raw.items()}


def attest(directory):
    from scr.DB.database import create_session_factory  # noqa: PLC0415

    state = journal_state(directory)
    pins = pin_check()
    sessions = create_session_factory()
    try:
        with sessions.kw['bind'].connect() as connection:
            schema_check(connection)
            drained_check(connection)
        if journal_state(directory) != state:
            raise Refused('journal_changed: repeat reconciliation against the current external journal')
        return {**state, 'format': READINESS_FORMAT, 'schema_revision': SCHEMA_REVISION, 'pins': pins}
    finally:
        sessions.kw['bind'].dispose()


def readiness_proof():
    command = compose_command()
    running = captured([*command, 'ps', '--status', 'running', '--services']).decode().splitlines()
    if set(running) & {'api', 'dispatcher', 'library-worker', 'mediated-writer', 'gateway'}:
        raise Refused('readers_running: stop all application readers/writers before approval')
    return json.loads(captured([*command, 'run', '--rm', '--no-deps', '--entrypoint', 'python', 'mediated-writer',
                               '-m', 'infrastructure.production.dr', 'attest', '/run/rag-dr']))


def private_file(path: Path):
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or path.stat().st_mode & 0o077:
        raise ValueError('unsafe private file')
    return path.read_bytes()


def backup_key(path: Path):
    key = private_file(path).strip()
    if not re.fullmatch(b'[0-9a-f]{128}', key):
        raise ValueError('invalid backup key')
    return key


def mac_file(path: Path, key: bytes):
    mac = hmac.new(hashlib.sha256(b'RAG-DR-MAC\0' + key).digest(), FORMAT, hashlib.sha256)
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            mac.update(block)
    return mac.hexdigest()


def crypt(source, target, key_path, *, decrypt=False):
    command = ['openssl', 'enc', '-aes-256-cbc', '-pbkdf2', '-iter', '200000', '-md', 'sha256', '-pass', 'file:' + str(key_path), '-in', str(source), '-out', str(target)]
    if decrypt:
        command.append('-d')
    if subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode:
        raise ValueError('backup encryption operation failed')
    target.chmod(0o600)


def seal(source: Path, target: Path, key_path: Path):
    key = backup_key(key_path)
    target.mkdir(mode=0o700)
    archive = source / '.archive.tar'
    try:
        with tarfile.open(archive, 'w') as tar:
            for child in sorted(source.iterdir()):
                if child != archive:
                    tar.add(child, arcname=child.name, recursive=True)
        encrypted = target / 'payload.enc'
        crypt(archive, encrypted, key_path)
        with encrypted.open('rb') as stream:
            os.fsync(stream.fileno())
        atomic_json(target / 'envelope.json', {'format': FORMAT.decode().strip(), 'mac': mac_file(encrypted, key)})
    finally:
        archive.unlink(missing_ok=True)


def unseal(source: Path, target: Path, key_path: Path):
    key = backup_key(key_path)
    if source.is_symlink() or {p.name for p in source.iterdir()} != {'payload.enc', 'envelope.json'}:
        raise ValueError('plaintext or unexpected backup files refused')
    envelope = json.loads(private_file(source / 'envelope.json'))
    encrypted = source / 'payload.enc'
    if encrypted.is_symlink() or envelope.get('format') != FORMAT.decode().strip() or not hmac.compare_digest(str(envelope.get('mac', '')), mac_file(encrypted, key)):
        raise ValueError('backup authentication failed')
    target.mkdir(mode=0o700)
    archive = target / '.archive.tar'
    try:
        crypt(encrypted, archive, key_path, decrypt=True)
        with tarfile.open(archive, 'r') as tar:
            members = tar.getmembers()
            for member in members:
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError('unsafe backup archive')
            if len({m.name for m in members}) != len(members):
                raise ValueError('duplicate backup archive member')
            for member in members:
                destination = target / member.name
                if member.isdir():
                    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tar.extractfile(member) as source_file, destination.open('xb') as output:
                        shutil.copyfileobj(source_file, output, 1024 * 1024)
                    destination.chmod(0o600)
    finally:
        archive.unlink(missing_ok=True)


def prune(root: Path, keep: int, days=30):
    if root.is_symlink() or not root.is_dir() or not 1 <= keep <= 9999 or not 1 <= days <= 30:
        raise ValueError('invalid retention settings')
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    candidates = []
    for entry in sorted(root.iterdir()):
        if not NAME.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        if not (entry / 'envelope.json').is_file() or not (entry / 'payload.enc').is_file():
            continue
        created = datetime.strptime(entry.name, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        if created < cutoff:
            shutil.rmtree(entry)  # Labels never override the derivative retention deadline.
        else:
            candidates.append(entry)
    for entry in candidates[:-keep]:
        shutil.rmtree(entry)


def journal_state(directory: Path):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('external tombstone directory required')
    journal = directory / 'tombstones.jsonl'
    raw = private_file(journal)
    sequence = 0
    for line in raw.splitlines():
        record = json.loads(line)
        if type(record.get('sequence')) is not int or record['sequence'] != sequence + 1:
            raise ValueError('tombstone journal sequence gap')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', record.get('resource_ref', '')):
            raise ValueError('invalid pseudonymous tombstone')
        sequence += 1
    return {'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': sequence}


def fence(directory: Path):
    state = journal_state(directory)
    (directory / 'readers-ready.json').unlink(missing_ok=True)
    return state


def approve(directory: Path, receipt: Path):
    (directory / 'readers-ready.json').unlink(missing_ok=True)
    state = journal_state(directory)
    value = json.loads(private_file(receipt))
    if any(value.get(k) != v for k, v in state.items()) or any(value.get(k) is not True for k in ('reconciled', 'writers_drained', 'readback_verified')):
        raise ValueError('tombstone replay receipt invalid')
    # Reconciliation flags are insufficient: an empty journal used to skip all
    # SQL checks. Obtain independent evidence from the stopped target stack.
    proof = readiness_proof()
    if (proof.get('format') != READINESS_FORMAT or proof.get('schema_revision') != SCHEMA_REVISION
            or any(proof.get(k) != v for k, v in state.items())
            or set(proof.get('pins', {})) != {'ASSISTANT_PIN_MANIFEST_FILE', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE'}
            or any(not re.fullmatch(r'[0-9a-f]{64}', v) for v in proof['pins'].values())
            or journal_state(directory) != state):
        raise Refused('readiness_proof_invalid: migrate schema, align approved pins and repeat reconciliation')
    # Atomic marker stays outside the rollback set. No restore starts services.
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix='.ready-')
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(proof, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / 'readers-ready.json')


def main():
    if len(os.sys.argv) > 1 and os.sys.argv[1] == 'drill':
        os.sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from tools.production.dr_backup import main as workflow  # noqa: PLC0415 -- host-only orchestration
        return workflow(os.sys.argv[1:])
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['seal', 'unseal', 'prune', 'fence', 'approve', 'attest'])
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action in {'seal', 'unseal'}:
            globals()[args.action](*(Path(p) for p in args.paths))
        elif args.action == 'prune':
            prune(Path(args.paths[0]), int(args.paths[1]), int(os.environ.get('RAG_BACKUP_RETENTION_DAYS', '30')))
        elif args.action == 'fence':
            fence(Path(args.paths[0]))
        elif args.action == 'attest':
            print(json.dumps(attest(Path(args.paths[0])), sort_keys=True))
        else:
            approve(*(Path(p) for p in args.paths))
    except Refused as error:
        parser.exit(1, 'DR operation refused; no readers may start: ' + str(error) + '\n')
    except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, json.JSONDecodeError):
        parser.exit(1, 'DR operation refused; no readers may start\n')
    except Exception:  # noqa: BLE001 -- database/provider exceptions must never expose SQL or secrets
        parser.exit(1, 'DR operation refused; no readers may start: schema/pins/datastore verification failed\n')


if __name__ == '__main__':
    raise SystemExit(main())
