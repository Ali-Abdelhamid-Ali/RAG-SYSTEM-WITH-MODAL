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
SCHEMA_REVISION = '20261023_permit_window'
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


PIN_TRANSITION_FORMAT = 'RAG-PIN-TRANSITION/1'


def transition_key(path: Path):
    """A dedicated operator key; never reuse backup, inference or permit keys."""
    raw = private_file(path).strip()
    if not re.fullmatch(b'[0-9a-f]{64}', raw):
        raise Refused('invalid_transition_key')
    return bytes.fromhex(raw.decode())


def transition_mac(value, key):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    return hmac.new(key, b'RAG-PIN-TRANSITION/1\0' + raw, hashlib.sha256).hexdigest()


def transition_journal(directory: Path, key: bytes):
    """Independent append-only DR audit; deletion replay never consumes declarations."""
    path = directory / 'pin-transitions.jsonl'
    if directory.is_symlink() or not directory.is_dir():
        raise Refused('invalid_transition_directory')
    records = []
    previous = '0' * 64
    if not path.exists():
        return records
    raw = private_file(path)
    if raw and not raw.endswith(b'\n'):
        raise Refused('invalid_transition_journal')
    for line in raw.splitlines():
        envelope = json.loads(line)
        value, signature = envelope['declaration'], envelope['signature']
        if (value.get('format') != PIN_TRANSITION_FORMAT or type(value.get('sequence')) is not int or value.get('sequence') != len(records) + 1
                or value.get('previous_sha256') != previous or not isinstance(signature, str)
                or not hmac.compare_digest(signature, transition_mac(value, key))):
            raise Refused('invalid_transition_journal')
        records.append(envelope)
        previous = hashlib.sha256(line).hexdigest()
    return records


def declare_pin_transition(directory: Path, key: bytes, declaration):
    with coordination_lock(directory):
        return _append_pin_transition(directory, key, declaration)


def _append_pin_transition(directory: Path, key: bytes, declaration):
    records = transition_journal(directory, key)
    if any(record['declaration']['roll_id'] == declaration['roll_id']
           and record['declaration'].get('phase', 'attested') == declaration.get('phase', 'attested') for record in records):
        raise Refused('transition_already_declared')
    path = directory / 'pin-transitions.jsonl'
    previous = hashlib.sha256(private_file(path).splitlines()[-1]).hexdigest() if records else '0' * 64
    value = {**declaration, 'format': PIN_TRANSITION_FORMAT, 'sequence': len(records) + 1, 'previous_sha256': previous}
    envelope = {'declaration': value, 'signature': transition_mac(value, key)}
    raw = json.dumps(envelope, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode) or os.fstat(descriptor).st_mode & 0o077:
            raise Refused('invalid_transition_journal')
        with os.fdopen(descriptor, 'ab', closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(directory)
    finally:
        os.close(descriptor)
    return envelope


def approve_pin_transition(directory: Path, marker: Path, expected_pins, proof, *, baseline_marker=None):
    """Only a stopped-target attestation may create an isolated candidate marker.

    No tombstones change in a pin-only reload. The existing approved marker is
    the reconciliation receipt; attest independently rechecks schema and drain.
    The authoritative journal stays live and shared by both bundles.
    """
    baseline = json.loads(private_file(baseline_marker or directory / 'readers-ready.json'))
    state = journal_state(directory)
    if (marker.exists() or marker.is_symlink() or marker.parent == directory
            or baseline.get('format') != READINESS_FORMAT or baseline.get('schema_revision') != SCHEMA_REVISION
            or any(baseline.get(k) != v or proof.get(k) != v for k, v in state.items())
            or proof.get('format') != READINESS_FORMAT or proof.get('schema_revision') != SCHEMA_REVISION
            or set(expected_pins) != {'ASSISTANT_PIN_MANIFEST_FILE', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE'}
            or proof.get('pins') != expected_pins
            or any(not re.fullmatch('[0-9a-f]{64}', v) for v in expected_pins.values())
            or baseline.get('pins', {}).get('ASSISTANT_RETRIEVAL_MANIFEST_FILE') != expected_pins['ASSISTANT_RETRIEVAL_MANIFEST_FILE']):
        raise Refused('pin_transition_attestation_invalid')
    atomic_json(marker, proof)
    return baseline


def synthetic_tombstone_proof(*, sessions, client, schema, library, writer, directory):
    """Disposable delta recovery test. Caller must supply isolated scratch ports.

    This exercises the RAG vault/result projection, never the native Frappe vault.
    The incremental rollback set excludes the append-only deletion journal.
    """
    from uuid import UUID, uuid4  # noqa: PLC0415

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
    from qdrant_client.models import PointStruct  # noqa: PLC0415
    from sqlalchemy import MetaData, delete, select  # noqa: PLC0415

    from contracts.assistant_v2.models import PrivateTuple, TupleFilter  # noqa: PLC0415
    from scr.DB.models.assistant_v2 import Dependency, Result  # noqa: PLC0415
    from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow, TombstoneRow, TupleCatalogRow, WriterSlotRow  # noqa: PLC0415
    from scr.DB.models.rag_chat_job import RagChatJob  # noqa: PLC0415
    from scr.integrations.library_writer import reconcile  # noqa: PLC0415
    from scr.stores.library.qdrant_boundary import IndexPoint  # noqa: PLC0415
    from scr.stores.library.tuple_schema import chunk_id, chunk_payload, mandatory_filter, tuple_tag  # noqa: PLC0415

    def encode(value):
        if isinstance(value, bytes):
            return {'$bytes': value.hex()}
        if isinstance(value, datetime):
            return {'$datetime': value.isoformat()}
        if isinstance(value, UUID):
            return {'$uuid': str(value)}
        raise TypeError('unsupported scratch snapshot value')

    def decode(value):
        if set(value) == {'$bytes'}:
            return bytes.fromhex(value['$bytes'])
        if set(value) == {'$datetime'}:
            return datetime.fromisoformat(value['$datetime'])
        if set(value) == {'$uuid'}:
            return UUID(value['$uuid'])
        return value

    def packed(value):
        return json.dumps(value, default=encode, sort_keys=True, separators=(',', ':'))

    site = 'dr-' + uuid4().hex + '.invalid'
    resource = PrivateTuple(site=site, owner_pseudonym='synthetic-owner', resource_id='synthetic-resource', resource_version=1)
    scope = TupleFilter(site=site, owner_pseudonym=resource.owner_pseudonym, any_of=[resource])
    tag, identity = tuple_tag(resource), chunk_id(resource, 0)
    collection = schema.collection('private')
    metadata = MetaData()
    metadata.reflect(bind=sessions.kw['bind'])

    def unrelated():
        # Compare exact row/point digests, including payloads and vector values.
        sql, vectors = {}, {}
        with sessions.kw['bind'].connect() as connection:
            for table in metadata.sorted_tables:
                rows = [dict(row) for row in connection.execute(select(table)).mappings()
                        if site not in row.values()]
                sql[table.name] = hashlib.sha256(packed(sorted(packed(row) for row in rows)).encode()).hexdigest()
        for entry in client.get_collections().collections:
            rows, offset = [], None
            while True:
                points, offset = client.scroll(collection_name=entry.name, offset=offset, limit=100,
                                                with_payload=True, with_vectors=True)
                rows.extend(point.model_dump(mode='json') for point in points if (point.payload or {}).get('tenant') != site)
                if offset is None:
                    break
            vectors[entry.name] = hashlib.sha256(packed(sorted(packed(row) for row in rows)).encode()).hexdigest()
        return {'sql': sql, 'vectors': vectors}

    baseline = unrelated()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expiry = now + timedelta(hours=1)
    nonce = os.urandom(12)
    created_ms = int(now.replace(tzinfo=timezone.utc).timestamp()*1000)
    expires_ms = int(expiry.replace(tzinfo=timezone.utc).timestamp()*1000)
    ciphertext = AESGCM(AESGCM.generate_key(bit_length=256)).encrypt(nonce, b'DR synthetic fixture', b'DR scratch only')
    digest = hashlib.sha256(b'DR synthetic fixture').hexdigest()
    job_id = uuid4()
    with sessions.begin() as session:
        session.add(TupleCatalogRow(site=site, tuple_tag=tag, resource_json=resource.model_dump(mode='json'), generation=1, catalog_version=1, state='active'))
        session.add(EncryptedChunkRow(tenant=site, chunk_id=identity, tuple_tag=tag, chunk_index=0, chunk_digest=digest,
            key_id='scratch-only', nonce=nonce, ciphertext=ciphertext, created_at_ms=created_ms, expires_at_ms=expires_ms))
        session.add(DerivativeText(site=site, dependency_id=identity, version=1, resource_json=resource.model_dump(mode='json'), digest=digest,
            generation=1, key_id='scratch-only', nonce=nonce, ciphertext=ciphertext, created_at=now, expires_at=expiry, state='active'))
        session.add(RagChatJob(id=job_id, job_key=hashlib.sha256(site.encode()).hexdigest(), kind='answer', owner_user_id='synthetic@example.invalid',
            site=site, channel_id='synthetic-channel', question_message_id='synthetic-question', source_revision=1, state='generated',
            v2_site=site, wire_job_id='synthetic-job', v2_owner='synthetic-owner', v2_channel='synthetic-channel'))
        session.flush()
        session.add(Dependency(site=site, job_id='synthetic-job', source_revision=1, dependency_hash=digest, dependency_id=identity,
            ordinal=0, kind='chunk', digest=digest, dependency_version=1, resource_kind='private', resource_id=resource.resource_id,
            resource_version=1, owner_pseudonym=resource.owner_pseudonym, derived_from_json=[], expires_at=expiry))
        session.add(Result(site=site, job_id='synthetic-job', source_revision=1, owner_pseudonym='synthetic-owner', channel_id='synthetic-channel',
            result_id='synthetic-result', event_id='synthetic-event', dependency_hash=digest, manifest_json={}, algorithm='AES-256-GCM',
            key_id='scratch-only', nonce=nonce, ciphertext=ciphertext, ciphertext_digest=hashlib.sha256(ciphertext).hexdigest(), aad_digest=digest,
            state='receipted', stream_sequence=1, vault_id='synthetic-vault', created_at=now, expires_at=expiry, next_attempt_at=now))
    point = PointStruct(id=identity, vector=[1.0] + [0.0]*1023, payload=chunk_payload(resource, chunk_index=0, chunk_digest=digest))
    writer.publish(collection=collection, scope=scope, generation=1,
                   points=[IndexPoint(identity, point.payload, tuple(point.vector))])
    models = (RagChatJob, TupleCatalogRow, WriterSlotRow, EncryptedChunkRow, DerivativeText, Dependency, Result)
    delta = {}
    with sessions() as session:
        for model in models:
            column = model.tenant if model is EncryptedChunkRow else model.site
            delta[model.__tablename__] = [dict(row) for row in session.execute(select(model.__table__).where(column == site)).mappings()]
    snapshot = directory / 'synthetic-incremental.json'
    atomic_json(snapshot, {'rows': json.loads(packed(delta)), 'point': point.model_dump(mode='json')})
    journal = directory / 'synthetic-tombstones.jsonl'
    record = {'sequence': 1, 'site': site, 'resource_ref': resource.resource_id, 'tombstone': {
        'resource_id': resource.resource_id, 'resource_version': 1, 'generation': 2, 'catalog_version': 2,
        'reason': 'revoked', 'occurred_at_ms': int(now.replace(tzinfo=timezone.utc).timestamp()*1000)}}
    journal.write_text(json.dumps(record) + '\n')
    journal.chmod(0o600)

    def readback(deleted):
        with sessions() as session:
            chunk = session.get(EncryptedChunkRow, (site, identity))
            derivative = session.get(DerivativeText, (site, identity, 1))
            result = session.get(Result, (site, 'synthetic-result'))
            catalog = session.get(TupleCatalogRow, (site, tag))
            points = client.retrieve(collection_name=collection, ids=[identity], with_payload=True, with_vectors=True)
            count = client.count(collection_name=collection, count_filter=mandatory_filter(scope), exact=True).count
            valid = (chunk is None and derivative is None and result.ciphertext == b'' and result.state == 'refused'
                     and catalog.state == 'purged' and not points and count == 0) if deleted else (
                         chunk is not None and chunk.ciphertext == ciphertext and derivative is not None
                         and derivative.ciphertext == ciphertext and result.ciphertext == ciphertext
                         and catalog.state == 'active' and len(points) == 1 and count == 1)
            if not valid:
                raise Refused('synthetic_tombstone_readback_failed')

    readback(False)
    reconcile(journal=journal, sessions=sessions, library=library, writer=writer)
    readback(True)
    # Restore the saved delta, deliberately resurrecting pre-revocation state.
    saved = json.loads(private_file(snapshot), object_hook=decode)
    with sessions.begin() as session:
        session.execute(delete(TombstoneRow).where(TombstoneRow.site == site))
        for model in reversed(models):
            column = model.tenant if model is EncryptedChunkRow else model.site
            session.execute(delete(model).where(column == site))
        for model in models:
            for row in saved['rows'][model.__tablename__]:
                session.execute(model.__table__.insert().values(**row))
    client.upsert(collection_name=collection, points=[PointStruct.model_validate(saved['point'])], wait=True)
    readback(False)
    receipt = reconcile(journal=journal, sessions=sessions, library=library, writer=writer)
    readback(True)
    if unrelated() != baseline:
        raise Refused('synthetic_tombstone_unrelated_state_changed')
    return {'proven': True, 'sequence': receipt['sequence'], 'sql_verified': True,
            'vault_projection_verified': True, 'qdrant_verified': True, 'unrelated_unchanged': True}


def run_synthetic_tombstone():
    """Only callable in the generated isolated Compose with scratch credentials."""
    from qdrant_client import QdrantClient  # noqa: PLC0415

    from scr.DB.database import create_session_factory  # noqa: PLC0415
    from scr.exchange.library import LibraryPush  # noqa: PLC0415
    from scr.shared.secret_keys import load_keys  # noqa: PLC0415
    from scr.stores.library.mediated_writer import MediatedWriter  # noqa: PLC0415
    from scr.stores.library.qdrant_boundary import QdrantBoundary  # noqa: PLC0415
    from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger  # noqa: PLC0415
    from scr.stores.library.tuple_schema import EmbeddingSchema  # noqa: PLC0415

    if os.environ.get('RAG_DR_SYNTHETIC_ISOLATED') != '1':
        raise Refused('synthetic_requires_isolated_drill')
    config = json.loads(Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']).read_bytes())
    schemas = [EmbeddingSchema(**value) for value in config['index_schemas']]
    sessions = create_session_factory()
    client = QdrantClient(url=os.environ['RAVEN_LIBRARY_QDRANT_URL'], api_key=Path(os.environ['RAVEN_LIBRARY_QDRANT_API_KEY_FILE']).read_text().strip())
    try:
        boundaries = [QdrantBoundary(client=client, schema=schema, writable=True) for schema in schemas]
        writer = MediatedWriter(boundary=boundaries[0], ledger=SQLWriterLedger(sessions), derivatives=SQLDerivativePurger(sessions), purge_boundaries=tuple(boundaries))
        return synthetic_tombstone_proof(sessions=sessions, client=client, schema=schemas[0],
            library=LibraryPush(sessions, load_keys(os.environ['ASSISTANT_FILES_KEY_FILE'])), writer=writer,
            directory=Path('/var/lib/rag-sandbox/output'))
    finally:
        client.close()
        sessions.kw['bind'].dispose()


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
