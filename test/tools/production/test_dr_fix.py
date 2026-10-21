"""DRD1 regressions: legacy schema, empty journal, rotation and isolated cleanup."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from contracts.assistant_v2.models import EncryptedResult
from contracts.assistant_v2.rules import result_aad, validate_result_digests
from infrastructure.production import dr, runtime_guard
from scr.DB.models.assistant_v2 import Base, Result
from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow, WriterSlotRow
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob
from scr.exchange.results import result_wire
from scr.integrations.library_writer import reconcile
from scr.shared.secret_keys import load_keys
from scr.stores.library.encrypted_text import EncryptedChunk
from tools.production import dr_backup, reencrypt


def private(path, data):
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    path.chmod(0o600)
    return path


@pytest.fixture
def sessions():
    engine = create_engine('sqlite://', hide_parameters=True)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE rag_alembic_version (version_num TEXT)'))
        connection.execute(text('INSERT INTO rag_alembic_version VALUES (:head)'), {'head': dr.SCHEMA_REVISION})
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def manifests(tmp_path, monkeypatch):
    pins = {name: hashlib.sha256(name.encode()).hexdigest() for name in
            ('model_digest', 'tokenizer_digest', 'image_digest', 'template_digest', 'policy_digest', 'embedding_digest', 'reranker_digest')}
    pins.update(template_version='test-template', policy_version='test-policy')
    embedding = dict(model='bge-m3', model_digest=pins['embedding_digest'], tokenizer_digest=pins['tokenizer_digest'], normalization='l2', dimension=1024)
    reranker = {**embedding, 'model': 'bge-reranker-v2-m3', 'model_digest': pins['reranker_digest']}
    retrieval = dict(approved_origin='https://retrieval:8443', embedding=embedding, reranker=reranker,
                     index_schemas=[{k: v for k, v in embedding.items() if k != 'model'}])
    paths = [private(tmp_path / 'pins.json', {'pins': pins}), private(tmp_path / 'retrieval.json', retrieval)]
    for name, path in zip(('ASSISTANT_PIN_MANIFEST_FILE', 'ASSISTANT_RETRIEVAL_MANIFEST_FILE'), paths, strict=True):
        monkeypatch.setenv(name, str(path))
    return paths


@pytest.fixture
def journal(tmp_path):
    path = tmp_path / 'state'
    path.mkdir(mode=0o700)
    private(path / 'tombstones.jsonl', '')
    return path


def legacy_copy():
    """Drill shape: 10 legacy tables, one version row, no ciphertext/ledger."""
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE rag_alembic_version (version_num TEXT)'))
        connection.execute(text("INSERT INTO rag_alembic_version VALUES ('20261015_retrieval_cited')"))
        for name in ('chats', 'messages', 'message_feedback', 'rag_chat_jobs', 'rag_library_jobs',
                     'rag_library_resources', 'rag_library_versions', 'rag_library_chunks', 'rag_library_search_leases'):
            connection.execute(text('CREATE TABLE ' + name + ' (id TEXT)'))
    return sessionmaker(bind=engine)


@pytest.mark.parametrize('apply', [False, True])
def test_drd1_restored_legacy_migration_refuses_actionably_before_orm_queries(apply):
    sessions = legacy_copy()
    try:
        with pytest.raises(dr.Refused, match='schema_upgrade_required.*alembic upgrade head'):
            reencrypt.migrate(sessions, text_keys=None, parts_keys=None, result_keys=None, apply=apply)
    finally:
        sessions.kw['bind'].dispose()


@pytest.mark.parametrize('defect', ['legacy', 'missing-table', 'wrong-pins', 'active-writer'])
def test_drd1_actual_empty_reconciliation_cannot_approve_incompatible_target(sessions, manifests, journal, monkeypatch, defect):
    target = legacy_copy() if defect == 'legacy' else sessions
    if defect == 'missing-table':
        with target.kw['bind'].begin() as connection:
            connection.execute(text('DROP TABLE rag_encrypted_chunks'))
    elif defect == 'wrong-pins':
        value = json.loads(manifests[1].read_text())
        value['embedding']['model_digest'] = hashlib.sha256(b'wrong-model').hexdigest()
        private(manifests[1], value)
    elif defect == 'active-writer':
        with target.begin() as session:
            session.add(WriterSlotRow(token='slot', site='test.invalid', scope_json={}, generation=1,
                                      state='unknown', created_at=datetime.now(timezone.utc)))
    # Reproduce the real bug, without relaxing the receipt: zero journal lines
    # means legacy reconcile touches neither the library nor the database.
    receipt = reconcile(journal=journal / 'tombstones.jsonl', sessions=target, library=None, writer=None)
    assert all(receipt[k] for k in ('reconciled', 'writers_drained', 'readback_verified'))
    path = private(journal.parent / 'receipt.json', receipt)
    private(journal / 'readers-ready.json', dr.journal_state(journal))
    monkeypatch.setattr('scr.DB.database.create_session_factory', lambda: target)
    monkeypatch.setattr(dr, 'readiness_proof', lambda: dr.attest(journal))
    with pytest.raises(dr.Refused, match='schema_|pins_|producers_'):
        dr.approve(journal, path)
    assert not (journal / 'readers-ready.json').exists()
    with pytest.raises(OSError):
        runtime_guard.check(journal)


def test_current_empty_install_can_approve_but_pin_change_refuses_start(sessions, manifests, journal, monkeypatch):
    monkeypatch.setattr('scr.DB.database.create_session_factory', lambda: sessions)
    monkeypatch.setattr(dr, 'readiness_proof', lambda: dr.attest(journal))
    receipt = private(journal.parent / 'receipt.json', {**dr.journal_state(journal), 'reconciled': True, 'writers_drained': True, 'readback_verified': True})
    dr.approve(journal, receipt)
    runtime_guard.check(journal)
    private(manifests[0], {})
    with pytest.raises(ValueError, match='pins changed'):
        runtime_guard.check(journal)


def test_legacy_empty_journal_ready_marker_is_retired(journal):
    private(journal / 'readers-ready.json', dr.journal_state(journal))
    with pytest.raises(ValueError):
        runtime_guard.check(journal)


def ring(path, purpose, site='test.invalid'):
    keys = {purpose + '-v' + str(i): os.urandom(32) for i in (1, 2)}
    private(path, [{'site': site, 'key_id': name, 'key_b64': base64.b64encode(key).decode(),
                    'status': 'active' if name.endswith('v2') else 'retiring'} for name, key in keys.items()])
    return load_keys(path), keys


def seed_ciphertext(sessions, keys):
    plaintext = b'UNLOGGED-SYNTHETIC-CONTENT'
    row = EncryptedChunk('test.invalid', 'chunk', 'a' * 64, 0, hashlib.sha256(plaintext).hexdigest(),
                         'text-v1', os.urandom(12), b'', 1000, 2000)
    ciphertext = AESGCM(keys['text-v1']).encrypt(row.nonce, plaintext, row.aad())
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        session.add(EncryptedChunkRow(**{**asdict(row), 'ciphertext': ciphertext}))
        session.add(DerivativeText(site=row.tenant, dependency_id=row.chunk_id, version=1, resource_json={'resource_version': 1},
                                   digest=row.chunk_digest, generation=1, key_id=row.key_id, nonce=row.nonce, ciphertext=ciphertext,
                                   created_at=now, expires_at=now + timedelta(days=1), state='active'))
    return row, ciphertext, plaintext


def test_rotation_authenticates_and_reencrypts_real_chunks_and_registry_atomically(sessions, tmp_path):
    lookup, keys = ring(tmp_path / 'text.keyring', 'text')
    row, original, plaintext = seed_ciphertext(sessions, keys)
    dry = reencrypt.migrate(sessions, text_keys=lookup, parts_keys=None, result_keys=None)
    assert dry['status'] == 'DRY_RUN' and dry['changed'] == 2
    with sessions() as session:
        assert session.get(EncryptedChunkRow, (row.tenant, row.chunk_id)).ciphertext == original
    applied = reencrypt.migrate(sessions, text_keys=lookup, parts_keys=None, result_keys=None, apply=True)
    assert applied['changed'] == 2 and applied['ciphertext_coverage']
    verified = reencrypt.migrate(sessions, text_keys=lookup, parts_keys=None, result_keys=None, verify_only=True)
    assert verified['changed'] == 0
    with sessions() as session:
        for model in (EncryptedChunkRow, DerivativeText):
            value = session.scalar(select(model))
            assert value.key_id == 'text-v2'
            aad = EncryptedChunk(**{**asdict(row), 'key_id': value.key_id}).aad()
            assert AESGCM(keys['text-v2']).decrypt(value.nonce, value.ciphertext, aad) == plaintext
            with pytest.raises(InvalidTag):
                AESGCM(keys['text-v1']).decrypt(value.nonce, value.ciphertext, aad)


def test_rotation_failure_rolls_back_previously_rotated_rows(sessions, tmp_path):
    lookup, keys = ring(tmp_path / 'text.keyring', 'text')
    row, original, _ = seed_ciphertext(sessions, keys)
    with sessions.begin() as session:
        value = session.scalar(select(DerivativeText))
        value.ciphertext = os.urandom(32)
    with pytest.raises(InvalidTag):
        reencrypt.migrate(sessions, text_keys=lookup, parts_keys=None, result_keys=None, apply=True)
    with sessions() as session:
        value = session.get(EncryptedChunkRow, (row.tenant, row.chunk_id))
        assert (value.key_id, value.ciphertext) == ('text-v1', original)


def test_rotation_parts_uses_original_job_aad_and_preserves_ttl(sessions, tmp_path):
    lookup, keys = ring(tmp_path / 'parts.keyring', 'parts')
    nonce = os.urandom(12)
    expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
    with sessions.begin() as session:
        session.add(RagLibraryJob(job_key='b' * 64, kind='v2-part', state='staging', v2_site='test.invalid', v2_key_id='parts-v1',
                                 v2_nonce=nonce, v2_bytes=AESGCM(keys['parts-v1']).encrypt(nonce, b'part', ('b' * 64).encode()), v2_expires_at=expiry))
    report = reencrypt.migrate(sessions, text_keys=None, parts_keys=lookup, result_keys=None, apply=True)
    assert report['parts'] == report['changed'] == 1
    with sessions() as session:
        value = session.scalar(select(RagLibraryJob))
        assert value.v2_expires_at == expiry
        assert AESGCM(keys['parts-v2']).decrypt(value.v2_nonce, value.v2_bytes, value.job_key.encode()) == b'part'


def test_empty_current_schema_has_no_ciphertext_recovery_coverage(sessions):
    report = reencrypt.migrate(sessions, text_keys=None, parts_keys=None, result_keys=None, verify_only=True)
    assert not report['ciphertext_coverage']


def test_online_recovery_fails_lost_chat_attempts_without_redispatch_or_expiry_extension(sessions):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    identities = {}
    with sessions.begin() as session:
        for index, state in enumerate(('pending', 'generating', 'waiting', 'generated', 'delivered', 'uncertain')):
            identity = identities[state] = uuid4()
            session.add(RagChatJob(id=identity, job_key=str(index) * 64, kind='answer',
                                   owner_user_id='synthetic@example.invalid', site='test.invalid', channel_id='thread',
                                   question_message_id='question-' + str(index), state=state, lease_fence=4,
                                   expires_at=now + timedelta(hours=1), accepted_at=now))
    report = reencrypt.recover_online_jobs(sessions)
    assert report['failed_jobs'] == 3 and report['redispatched'] == 0
    with sessions() as session:
        for state, identity in identities.items():
            row = session.get(RagChatJob, identity)
            lost = state in {'generating', 'waiting', 'uncertain'}
            assert row.state == ('failed' if lost else state)
            assert row.lease_fence == (5 if lost else 4)
            assert row.expires_at == now + timedelta(hours=1)
            assert row.accepted_at == now
    # Idempotent recovery cannot advance fences again or grant permission to an
    # unknown vector writer, even when all chat attempts have been resolved.
    assert reencrypt.recover_online_jobs(sessions)['failed_jobs'] == 0
    with sessions.begin() as session:
        session.add(WriterSlotRow(token='unknown-send', site='test.invalid', scope_json={}, generation=1, state='unknown', created_at=now))
    with pytest.raises(dr.Refused, match='producers_not_drained'):
        reencrypt.migrate(sessions, text_keys=None, parts_keys=None, result_keys=None, verify_only=True)


def test_rotation_cli_requires_external_fence_before_even_connecting(journal, tmp_path, monkeypatch, capsys):
    private(journal / 'readers-ready.json', dr.journal_state(journal))
    def forbidden():
        pytest.fail('rotation must refuse before database access')
    monkeypatch.setattr(reencrypt, 'create_session_factory', forbidden)
    assert reencrypt.main(['--state-dir', str(journal), '--text-keyring', str(tmp_path / 'missing-text'),
                           '--parts-keyring', str(tmp_path / 'missing-parts'), '--apply']) == 1
    assert 'readers_not_fenced' in capsys.readouterr().err


def test_result_rotation_reconstructs_full_binding_preserves_aad_and_recomputes_digests(sessions, tmp_path):
    vectors = json.loads((dr_backup.ROOT / 'contracts/assistant_v2/vectors/valid.json').read_text())
    wire = EncryptedResult.model_validate(next(v['value'] for v in vectors if v['schema'] == 'encrypted_result'))
    lookup, keys = ring(tmp_path / 'result.keyring', 'result', wire.binding.site)
    wire = wire.model_copy(update={'key_id': 'result-v1'})
    nonce = os.urandom(12)
    aad = result_aad(wire)
    ciphertext = AESGCM(keys['result-v1']).encrypt(nonce, b'SYNTHETIC-RESULT', aad)
    b = wire.binding
    created = datetime.fromtimestamp(wire.created_at_ms / 1000, timezone.utc)
    expiry = datetime.fromtimestamp(wire.expires_at_ms / 1000, timezone.utc)
    with sessions.begin() as session:
        session.add(Result(site=b.site, job_id=b.job_id, source_revision=b.source_revision, owner_pseudonym=b.owner_pseudonym,
                           channel_id=b.channel_id, result_id=wire.result_id, event_id=wire.event_id, dependency_hash=wire.dependency_hash,
                           manifest_json=wire.manifest.model_dump(mode='json'), algorithm=wire.algorithm, key_id='result-v1', nonce=nonce,
                           ciphertext=ciphertext, ciphertext_digest=hashlib.sha256(ciphertext).hexdigest(), aad_digest=hashlib.sha256(aad).hexdigest(),
                           state='receipted', stream_sequence=1, created_at=created, expires_at=expiry, next_attempt_at=created))
    report = reencrypt.migrate(sessions, text_keys=None, parts_keys=None, result_keys=lookup, apply=True)
    assert report['results'] == report['changed'] == 1
    with sessions() as session:
        value = session.scalar(select(Result))
        rotated = result_wire(value, b)
        validate_result_digests(rotated)
        assert rotated.key_id == 'result-v2'
        assert rotated.expires_at_ms == wire.expires_at_ms
        assert AESGCM(keys['result-v2']).decrypt(value.nonce, value.ciphertext, result_aad(rotated)) == b'SYNTHETIC-RESULT'
        with pytest.raises(InvalidTag):
            AESGCM(keys['result-v1']).decrypt(value.nonce, value.ciphertext, result_aad(rotated))


@pytest.mark.parametrize('failure', ['backup', 'verify', None])
def test_scheduled_backup_prunes_even_when_backup_or_authentication_fails(monkeypatch, failure):
    calls = []
    def run(name):
        calls.append(name)
        if failure == name:
            raise dr.Refused('failure')
        return Path('/backups/20261021T030000Z')
    monkeypatch.setattr(dr_backup, 'online_backup', lambda: run('backup'))
    monkeypatch.setattr(dr_backup, 'verify_backup', lambda *_: run('verify'))
    monkeypatch.setattr(dr_backup, 'prune_backups', lambda: run('prune'))
    if failure:
        with pytest.raises(dr.Refused):
            dr_backup.scheduled()
    else:
        assert dr_backup.scheduled()['status'] == 'BACKUP_AUTHENTICATED_AND_VERIFIED'
    assert calls[-1] == 'prune'
    assert calls[:-1] == (['backup'] if failure == 'backup' else ['backup', 'verify'])


@pytest.fixture
def drill_args(tmp_path, manifests, journal):
    for purpose in ('text', 'parts', 'result'):
        ring(tmp_path / (purpose + '.keyring'), purpose)
    scratch = tmp_path / 'scratch'
    scratch.mkdir(mode=0o700)
    backup = tmp_path / '20261021T030000Z'
    backup.mkdir()
    return SimpleNamespace(backup=backup, backup_key=tmp_path / 'backup.key', journal=journal / 'tombstones.jsonl',
                           pins=manifests[0], retrieval_pins=manifests[1], text_keyring=tmp_path / 'text.keyring',
                           parts_keyring=tmp_path / 'parts.keyring', result_keyring=tmp_path / 'result.keyring',
                           site='test.invalid', scratch=scratch, encrypted_scratch=True, min_free_mb=0, legacy=True,
                           app_image='app:reviewed', db_image='mariadb:reviewed', qdrant_image='qdrant:reviewed')


@pytest.mark.parametrize('synthetic', [False, True])
def test_drill_config_has_only_scratch_resources_and_no_serving_egress(drill_args, monkeypatch, synthetic):
    drill_args.synthetic_tombstone = synthetic
    work = drill_args.scratch / 'work'
    work.mkdir()
    monkeypatch.setattr(os, 'chown', lambda *_: None)
    config = dr_backup.make_config(work, drill_args, 'rag-dr-test')
    assert config['networks'] == {'isolated': {'internal': True, 'name': 'rag-dr-test-isolated'}}
    assert set(config['services']) == {'mariadb-rag', 'qdrant', 'mediated-writer'}
    for service in config['services'].values():
        assert not service.get('ports') and service['networks'] == ['isolated']
        assert service['pull_policy'] == 'never' and service['restart'] == 'no'
        assert service['mem_limit'] == service['memswap_limit'] == '768m'
        for mount in service.get('volumes', []):
            assert Path(mount['source']).is_relative_to(work) or mount['source'] in {str(dr_backup.TOOLS / 'reencrypt.py'), str(dr_backup.ROOT / 'infrastructure/production/dr.py')}
    assert (config['services']['mediated-writer']['environment'].get('RAG_DR_SYNTHETIC_ISOLATED') == '1') is synthetic
    assert (work / 'state/tombstones.jsonl').read_bytes() == drill_args.journal.read_bytes()


@pytest.mark.parametrize('failure', ['load', 'migrate', 'apply', 'verify', 'replay', None])
def test_one_command_drill_orders_stages_and_destroys_on_every_failure(drill_args, monkeypatch, failure):
    calls = []
    monkeypatch.setattr(os, 'chown', lambda *_: None)
    monkeypatch.setattr(dr_backup, 'validate_contents', lambda *_: {})
    def load(*_):
        calls.append('load')
        if failure == 'load':
            raise dr.Refused('load-failed')
    monkeypatch.setattr(dr_backup, 'load_contents', load)
    monkeypatch.setattr(dr_backup, 'helper', lambda *_args, **_kwargs: b'')
    def capture(command, **_kwargs):
        calls.append(command)
        stage = 'migrate' if 'alembic' in command else 'apply' if '--apply' in command else 'verify' if '--verify-only' in command else 'replay' if '--restore-reconcile' in command else ''
        if failure == stage:
            raise dr.Refused('stage-failed')
        if 'DR_IMAGE_PREFLIGHT_OK' in command[-1]:
            return b'DR_IMAGE_PREFLIGHT_OK'
        if 'scr.integrations.library_writer' in command:
            return json.dumps({'sequence': 0}).encode()
        if '/run/reencrypt.py' in command:
            return json.dumps({'ciphertext_coverage': False}).encode()
        return b''
    monkeypatch.setattr(dr, 'captured', capture)
    monkeypatch.setattr(dr, 'approve', lambda *_: None)
    monkeypatch.setattr(runtime_guard, 'check', lambda *_: None)
    if failure:
        with pytest.raises(dr.Refused):
            dr_backup.drill(drill_args)
    else:
        report = dr_backup.drill(drill_args)
        assert report['destroyed'] and not report['recovery_proven']
        stages = ['migrate' if 'alembic' in c else 'apply' if '--apply' in c else 'verify' if '--verify-only' in c else 'replay'
                  for c in calls if isinstance(c, list) and ('alembic' in c or '--apply' in c or '--verify-only' in c or '--restore-reconcile' in c)]
        assert stages == ['migrate', 'apply', 'verify', 'replay']
    assert not list(drill_args.scratch.iterdir())
    assert any(isinstance(c, list) and 'down' in c and '--volumes' in c for c in calls)


@pytest.mark.parametrize('defect', [None, 'no-replay', 'chunk', 'vault', 'vector', 'unrelated-sql', 'unrelated-vector'])
def test_synthetic_incremental_restore_replays_real_deletion_and_checks_preservation(sessions, tmp_path, monkeypatch, defect):
    from qdrant_client.models import PointStruct

    from scr.exchange.library import LibraryPush
    from scr.stores.library.mediated_writer import MediatedWriter
    from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger
    from test.scr.stores.library.v2_support import SCHEMA, index

    with sessions.kw['bind'].begin() as connection:
        connection.execute(text('PRAGMA foreign_keys=ON'))
    boundary, client = index()
    writer = MediatedWriter(boundary=boundary, ledger=SQLWriterLedger(sessions), derivatives=SQLDerivativePurger(sessions))
    library = LibraryPush(sessions, None)
    # Existing content is independent of the synthetic fixture.
    with sessions.begin() as session:
        session.add(WriterSlotRow(token='unrelated', site='other.invalid', scope_json={}, generation=1, state='completed', created_at=datetime.now(timezone.utc)))
    client.upsert(collection_name=SCHEMA.collection('private'), points=[PointStruct(id=1, vector=[1.0]*1024, payload={'tenant': 'other.invalid'})])
    original = reconcile
    calls = []
    def replay(**kwargs):
        calls.append(kwargs['journal'].read_bytes())
        if len(calls) != 2:
            return original(**kwargs)
        with sessions() as session:
            chunk = session.scalar(select(EncryptedChunkRow))
            saved_chunk = {c.name: getattr(chunk, c.name) for c in chunk.__table__.columns}
        if defect == 'no-replay':
            return {'sequence': 1}
        receipt = original(**kwargs)
        if defect == 'chunk':
            with sessions.begin() as session:
                session.add(EncryptedChunkRow(**saved_chunk))
        elif defect == 'vault':
            with sessions.begin() as session:
                session.scalar(select(Result)).ciphertext = b'not-purged'
        elif defect == 'vector':
            record = json.loads(calls[-1])
            from contracts.assistant_v2.models import PrivateTuple
            from scr.stores.library.tuple_schema import chunk_id
            resource = PrivateTuple(site=record['site'], owner_pseudonym='synthetic-owner', resource_id='synthetic-resource', resource_version=1)
            client.upsert(collection_name=SCHEMA.collection('private'), points=[PointStruct(id=chunk_id(resource, 0), vector=[1.0]*1024, payload={'tenant': record['site']})])
        elif defect == 'unrelated-sql':
            with sessions.begin() as session:
                session.get(WriterSlotRow, 'unrelated').generation += 1
        elif defect == 'unrelated-vector':
            client.upsert(collection_name=SCHEMA.collection('private'), points=[PointStruct(id=1, vector=[0.0]*1024, payload={'tenant': 'other.invalid'})])
        return receipt
    monkeypatch.setattr('scr.integrations.library_writer.reconcile', replay)
    try:
        arguments = dict(sessions=sessions, client=client, schema=SCHEMA, library=library, writer=writer, directory=tmp_path)
        if defect:
            with pytest.raises(dr.Refused, match='synthetic_tombstone_'):
                dr.synthetic_tombstone_proof(**arguments)
        else:
            assert dr.synthetic_tombstone_proof(**arguments) == {
                'proven': True, 'sequence': 1, 'sql_verified': True, 'vault_projection_verified': True,
                'qdrant_verified': True, 'unrelated_unchanged': True}
        assert len(calls) == 2 and calls[0] == calls[1]
        assert (tmp_path / 'synthetic-incremental.json').stat().st_mode & 0o077 == 0
    finally:
        client.close()


def test_synthetic_entry_refuses_outside_isolated_drill(monkeypatch):
    monkeypatch.delenv('RAG_DR_SYNTHETIC_ISOLATED', raising=False)
    with pytest.raises(dr.Refused, match='synthetic_requires_isolated_drill'):
        dr.run_synthetic_tombstone()


@pytest.mark.parametrize(('sequence', 'fence', 'enabled', 'coverage', 'legacy', 'proof'), [
    (0, 0, True, True, False, 'synthetic'),
    (0, 0, False, True, False, None),
    (2, 1, True, True, False, 'real-journal'),
    (1, 1, True, True, False, None),
    (0, 0, True, False, False, 'synthetic'),
    (0, 0, True, True, True, 'synthetic'),
])
def test_drill_later_delete_verdict_prefers_real_journal(drill_args, monkeypatch, sequence, fence, enabled, coverage, legacy, proof):
    calls = []
    drill_args.synthetic_tombstone, drill_args.legacy = enabled, legacy
    original_journal = drill_args.journal.read_bytes()
    monkeypatch.setattr(os, 'chown', lambda *_: None)
    monkeypatch.setattr(dr, 'unseal', lambda source, target, key: target.mkdir())
    monkeypatch.setattr(dr_backup, 'validate_contents', lambda *_: {'online': {'fence': {'sequence': fence}}})
    monkeypatch.setattr(dr_backup, 'check_current_journal', lambda *_: None)
    monkeypatch.setattr(dr_backup, 'load_contents', lambda *_: None)
    monkeypatch.setattr(dr_backup, 'helper', lambda *_args, **_kwargs: b'')
    def capture(command, **_kwargs):
        calls.append(command)
        if 'DR_IMAGE_PREFLIGHT_OK' in command[-1]:
            return b'DR_IMAGE_PREFLIGHT_OK'
        if 'scr.integrations.library_writer' in command:
            return json.dumps({'sequence': sequence}).encode()
        if '/run/reencrypt.py' in command:
            return json.dumps({'ciphertext_coverage': coverage}).encode()
        if 'run_synthetic_tombstone' in command[-1]:
            return json.dumps(dict.fromkeys(('proven', 'sql_verified', 'vault_projection_verified', 'qdrant_verified', 'unrelated_unchanged'), True)).encode()
        return b''
    monkeypatch.setattr(dr, 'captured', capture)
    monkeypatch.setattr(dr, 'approve', lambda *_: None)
    monkeypatch.setattr(runtime_guard, 'check', lambda *_: None)
    report = dr_backup.drill(drill_args)
    assert report['later_delete_proof'] == proof
    assert report['recovery_proven'] is bool(coverage and not legacy and proof)
    assert any('run_synthetic_tombstone' in command[-1] for command in calls) is (proof == 'synthetic')
    assert drill_args.journal.read_bytes() == original_journal
    assert not list(drill_args.scratch.iterdir())


@pytest.mark.parametrize('failure', ['command', 'invalid-proof', 'journal-changed'])
def test_synthetic_drill_failure_destroys_scratch(drill_args, monkeypatch, failure):
    drill_args.synthetic_tombstone = True
    calls = []
    monkeypatch.setattr(os, 'chown', lambda *_: None)
    monkeypatch.setattr(dr_backup, 'validate_contents', lambda *_: {})
    monkeypatch.setattr(dr_backup, 'load_contents', lambda *_: None)
    monkeypatch.setattr(dr_backup, 'helper', lambda *_args, **_kwargs: b'')
    def capture(command, **_kwargs):
        calls.append(command)
        if 'DR_IMAGE_PREFLIGHT_OK' in command[-1]:
            return b'DR_IMAGE_PREFLIGHT_OK'
        if 'scr.integrations.library_writer' in command:
            return b'{"sequence": 0}'
        if '/run/reencrypt.py' in command:
            return b'{"ciphertext_coverage": true}'
        if 'run_synthetic_tombstone' in command[-1]:
            if failure == 'command':
                raise dr.Refused('synthetic-failed')
            if failure == 'journal-changed':
                drill_args.journal.write_text('changed')
                return json.dumps(dict.fromkeys(('proven', 'sql_verified', 'vault_projection_verified', 'qdrant_verified', 'unrelated_unchanged'), True)).encode()
            return b'{"proven": true}'
        return b''
    monkeypatch.setattr(dr, 'captured', capture)
    monkeypatch.setattr(dr, 'approve', lambda *_: None)
    monkeypatch.setattr(runtime_guard, 'check', lambda *_: None)
    with pytest.raises(dr.Refused):
        dr_backup.drill(drill_args)
    assert any('down' in command and '--volumes' in command for command in calls)
    assert not list(drill_args.scratch.iterdir())
