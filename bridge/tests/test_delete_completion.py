# ruff: noqa: F811 -- imported pytest fixture
"""Per-document cleanup intent and native completion; no network or content."""
import base64
import copy
import importlib
import json
import runpy
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bridge.tests.test_acceptance_collectors import RUN, arm
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site


def _constrained_inbox(site, monkeypatch):
    """Execute the installed doctype's actual unique-index specs in SQLite.

    The portable Frappe double alone enforces only primary keys. No MariaDB or
    installed Frappe is available here; use real SQL uniqueness, including NULLs.
    """
    provisioning = importlib.import_module('raven_chat_bridge.provisioning')
    schema = json.loads((Path(provisioning.__file__).parent / 'raven_chat_bridge/doctype/assistant_inbox_receipt/assistant_inbox_receipt.json').read_text())
    columns = ['name', *[field['fieldname'] for field in schema['fields']]]
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE inbox (' + ','.join('"' + col + '" TEXT' for col in columns) + ', PRIMARY KEY(name))')
    indexes = []
    def add_unique(doctype, fields, name):
        if doctype == site.storage.INBOX:
            db.execute('CREATE UNIQUE INDEX "' + name + '" ON inbox (' + ','.join('"' + col + '"' for col in fields) + ')')
            indexes.append(tuple(fields))
    original_get_doc = site.f.get_doc
    def get_doc(value, name=None):
        if isinstance(value, dict) and value['doctype'] == 'Custom Field':
            value = {'name': value['dt'] + '-' + value['fieldname'], **value}
        return original_get_doc(value, name)
    monkeypatch.setattr(provisioning.lms_compatibility, 'assert_native_compatibility', lambda: None)
    monkeypatch.setattr(site.f, 'get_doc', get_doc)
    monkeypatch.setattr(site.f.db, 'add_unique', add_unique)
    provisioning.provision_lifecycle_schema()
    assert ('site', 'result_id') in indexes
    original_insert = site.Doc.insert
    def insert(doc, **kwargs):
        if doc.doctype == site.storage.INBOX:
            db.execute('INSERT INTO inbox VALUES (' + ','.join('?' for _ in columns) + ')',
                       [value.isoformat() if isinstance(value := getattr(doc, col, None), datetime) else value for col in columns])
        return original_insert(doc, **kwargs)
    monkeypatch.setattr(site.Doc, 'insert', insert)
    return db


@pytest.fixture
def constrained_inbox(site, cleanup):  # noqa: ARG001 -- cleanup installs the constraint-backed ledger
    return site.delete_receipt_db


@pytest.fixture
def cleanup(site, tmp_path, monkeypatch):
    site.delete_receipt_db = _constrained_inbox(site, monkeypatch)
    observer = arm(site)
    now = site.storage.now_ms()
    site.f.conf['assistant_acceptance_runs'][RUN].update(started_at_ms=now - 1000, release_commit='a' * 40)
    key = tmp_path / 'cleanup-key.json'
    key.write_text(json.dumps({'active_key_id': 'cleanup-test', 'keys': {'cleanup-test': base64.b64encode(secrets.token_bytes(32)).decode()}}))
    key.chmod(0o600)
    site.f.conf['assistant_cleanup_intent_keyring_file'] = str(key)
    signer = Ed25519PrivateKey.generate()
    public = tmp_path / 'observers.json'
    public.write_text(json.dumps({'writer': base64.b64encode(signer.public_key().public_bytes_raw()).decode()}))
    public.chmod(0o600)
    site.f.conf['assistant_acceptance_observer_public_key_file'] = str(public)
    site.f.session.user = 'operator'
    site.put('File', 'temporary', file_name='acceptance-' + RUN + '.pdf', is_private=1,
        attached_to_doctype='Course Lesson', attached_to_name='L1', creation=site.storage.utc(now), modified=site.storage.utc(now))
    try:
        yield observer, signer
    finally:
        site.delete_receipt_db.close()


def bind_delete(site, observer, doctype, name):
    doc = site.f.get_doc(doctype, name)
    observer.bind_cleanup(RUN, doctype, name)
    observer.cleanup_deleting(doc, 'on_trash')
    del site.rows[doctype][name]
    site.f.db.commit()
    return observer.native_delete(RUN, doctype, name)


def writer_frame(site, observer, signer, observed):
    payload = {k: observed[k] for k in ('run_id', 'resource', 'intent_id', 'intent_sha256', 'tombstone_id',
        'deleted_at_ms', 'expires_at_ms', 'resources', 'job_ids')}
    payload.update(writer_receipt_id='writer-receipt', writer_fenced=True, producers_drained=True, readback_verified=True,
        vector_count=0, text_count=0, writer_cleanup_at_ms=site.storage.now_ms())
    resource = observed['resource']
    is_b = resource.get('owner_pseudonym') == site.policy.opaque('owner', B)
    frame = {'kind': 'delete_writer', 'site': 'university.invalid', 'owner_pseudonym': site.policy.opaque('owner', B if is_b else A),
        'channel_id': 'dm-b' if is_b else 'dm-a', 'release_commit': 'a' * 40,
        'observed_at_ms': site.storage.now_ms(), 'expires_at_ms': observed['expires_at_ms'],
        'selectors': {'run_id': RUN, 'doctype': resource['doctype'], 'name': resource['name']}, 'payload': payload}
    return {'observation': frame, 'signature': base64.b64encode(signer.sign(b'acceptance-observation-v2\0' + observer.cleanup_bytes(frame))).decode()}


@pytest.mark.parametrize('doctype,name', [('File', 'temporary'), ('LMS Enrollment', 'enrollment-a'), ('LMS Enrollment', 'enrollment-b')])
def test_creation_binds_signed_intent_before_catalog_and_in_same_transaction(site, cleanup, doctype, name):
    observer, _ = cleanup
    before = len(site.trace)
    observer.cleanup_created(site.f.get_doc(doctype, name), 'after_insert')
    intent = observer.cleanup_intent(RUN, doctype, name)
    assert intent['resource']['name'] == name and intent['resource']['doctype'] == doctype
    assert intent['expires_at_ms'] == observer.run(RUN)['expires_at_ms']
    assert not any(t[0] in ('commit', 'close', 'enqueue') for t in site.trace[before:])
    assert not site.rows.get(site.storage.OUTBOX)
    ledger = [r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'acceptance-cleanup']
    assert len(ledger) == 1 and len(json.dumps(ledger[0], default=str).encode()) < 2048
    assert A not in json.dumps(ledger, default=str) and B not in json.dumps(ledger, default=str)
    observer.cleanup_created(site.f.get_doc(doctype, name), 'after_insert')
    assert len(site.rows[site.storage.INBOX]) == 1
    site.f.db.rollback()
    with pytest.raises(PermissionError): observer.cleanup_intent(RUN, doctype, name)


@pytest.mark.parametrize('doctype,name', [('File', 'temporary'), ('LMS Enrollment', 'enrollment-a')])
def test_missing_intent_and_uncommitted_or_absent_consumption_refuse(site, cleanup, doctype, name):
    observer, _ = cleanup
    doc = site.f.get_doc(doctype, name)
    with pytest.raises(PermissionError): observer.cleanup_deleting(doc)
    observer.bind_cleanup(RUN, doctype, name)
    site.f.db.commit()
    with pytest.raises(PermissionError): observer.native_delete(RUN, doctype, name)
    observer.cleanup_deleting(doc)
    with pytest.raises(PermissionError): observer.native_delete(RUN, doctype, name)
    site.f.db.rollback()
    del site.rows[doctype][name]
    site.f.db.commit()
    with pytest.raises(PermissionError): observer.native_delete(RUN, doctype, name)


@pytest.mark.parametrize('doctype,name', [('File', 'temporary'), ('LMS Enrollment', 'enrollment-a'), ('LMS Enrollment', 'enrollment-b')])
def test_exact_deletion_requires_signed_writer_before_native_cleanup_and_is_idempotent(site, cleanup, constrained_inbox, monkeypatch, doctype, name):
    observer, signer = cleanup
    doc = site.f.get_doc(doctype, name)
    observed = bind_delete(site, observer, doctype, name)
    assert observed['native_absent'] and observed['writer_receipt_id'] is None
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, doctype, name, {})
    frame = writer_frame(site, observer, signer, observed)
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    completed = observer.purge_delete_vaults(RUN, doctype, name, frame)
    assert completed['writer_receipt_id'] == 'writer-receipt' and completed['vault_count'] == 0
    assert completed['native_cleanup_at_ms'] >= frame['observation']['payload']['writer_cleanup_at_ms']
    names = set(site.rows[site.storage.INBOX])
    observer.cleanup_deleting(doc)
    repeated = observer.purge_delete_vaults(RUN, doctype, name, frame)
    assert repeated['tombstone_id'] == observed['tombstone_id'] and set(site.rows[site.storage.INBOX]) == names
    assert repeated['native_cleanup_at_ms'] == completed['native_cleanup_at_ms']
    intent = observed['intent_id']
    receipts = list(constrained_inbox.execute('SELECT record_kind, result_id FROM inbox WHERE result_id IS NOT NULL ORDER BY record_kind'))
    assert receipts == [('acceptance-cleaned', intent + ':cleaned'), ('acceptance-delete', intent + ':delete')]
    inventory = observer.cleanup_inventory(RUN)['intents'][0]['deletion']
    assert inventory['intent_id'] == intent and inventory['writer_receipt_id'] == completed['writer_receipt_id']
    assert inventory['native_cleanup_at_ms'] == completed['native_cleanup_at_ms']
    # Even a different document/event name cannot consume either result twice.
    for kind, _result_id in receipts:
        duplicate = dict(site.rows[site.storage.INBOX][site.storage.identity(kind, intent)])
        duplicate.update(name='duplicate-' + kind, event_id='duplicate-' + kind)
        with pytest.raises(sqlite3.IntegrityError, match='inbox.site, inbox.result_id'):
            site.f.get_doc(duplicate).insert()
    assert site.rows['Raven Message']['q-a']['text'] == '<p>question a</p>'
    site.rows[doctype][name] = vars(doc)
    with pytest.raises(PermissionError): observer.bind_cleanup(RUN, doctype, name)


def test_legacy_consumed_intent_can_finish_without_rewriting_delete_receipt(site, cleanup, constrained_inbox):
    observer, signer = cleanup
    observer.bind_cleanup(RUN, 'LMS Enrollment', 'enrollment-a')
    intent = observer.cleanup_intent(RUN, 'LMS Enrollment', 'enrollment-a')
    receipt_id = site.storage.identity('acceptance-delete', intent['intent_id'])
    site.storage.insert(site.storage.INBOX, receipt_id, site='university.invalid', record_kind='acceptance-delete',
        event_id=receipt_id, cursor=RUN, result_id=intent['intent_id'], payload_digest=intent['intent_sha256'],
        fence=0, committed_at=site.storage.utc(site.storage.now_ms()))
    del site.rows['LMS Enrollment']['enrollment-a']
    site.f.db.commit()
    before = dict(site.rows[site.storage.INBOX][receipt_id])
    observed = observer.native_delete(RUN, 'LMS Enrollment', 'enrollment-a')
    completed = observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', writer_frame(site, observer, signer, observed))
    assert completed['writer_receipt_id'] == 'writer-receipt'
    assert site.rows[site.storage.INBOX][receipt_id] == before
    assert constrained_inbox.execute('SELECT COUNT(*) FROM inbox WHERE result_id IS NOT NULL').fetchone()[0] == 2


def test_resume_missing_file_requires_verified_consumption_and_unexpired_intent(site, cleanup, monkeypatch):
    observer, _ = cleanup
    observer.bind_cleanup(RUN, 'File', 'temporary')
    doc = site.f.get_doc('File', 'temporary')
    del site.rows['File']['temporary']
    with pytest.raises(PermissionError): observer.bind_cleanup(RUN, 'File', 'temporary')
    observer.cleanup_deleting(doc)
    site.f.db.commit()
    original_get_doc = site.f.get_doc
    monkeypatch.setattr(site.f, 'get_doc', lambda *args, **kw: pytest.fail('resume recreated or loaded File')
        if args[:2] == ('File', 'temporary') else original_get_doc(*args, **kw))
    intent = observer.bind_cleanup(RUN, 'File', 'temporary')
    assert intent['resource']['name'] == 'temporary'
    monkeypatch.setattr(site.storage, 'now_ms', lambda: intent['expires_at_ms'])
    with pytest.raises(PermissionError): observer.bind_cleanup(RUN, 'File', 'temporary')


@pytest.mark.parametrize('kind', ['acceptance-delete', 'acceptance-cleaned'])
@pytest.mark.parametrize('field,value', [('result_id', 'foreign'), ('payload_digest', '0' * 64),
    ('site', 'foreign.invalid'), ('cursor', 'c' * 32), ('record_kind', 'receipt'), ('event_id', 'foreign')])
def test_receipt_binding_tampering_refuses_readback_and_repeat_cleanup(site, cleanup, kind, field, value):
    observer, signer = cleanup
    observed = bind_delete(site, observer, 'LMS Enrollment', 'enrollment-a')
    frame = writer_frame(site, observer, signer, observed)
    observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)
    receipt = site.rows[site.storage.INBOX][site.storage.identity(kind, observed['intent_id'])]
    receipt[field] = value
    with pytest.raises(PermissionError): observer.native_delete(RUN, 'LMS Enrollment', 'enrollment-a')
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)


def test_repeat_cleanup_refuses_a_different_signed_writer_receipt(site, cleanup):
    observer, signer = cleanup
    observed = bind_delete(site, observer, 'LMS Enrollment', 'enrollment-a')
    frame = writer_frame(site, observer, signer, observed)
    completed = observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)
    frame['observation']['payload']['writer_receipt_id'] = 'other-writer-receipt'
    frame['signature'] = base64.b64encode(signer.sign(b'acceptance-observation-v2\0' + observer.cleanup_bytes(frame['observation']))).decode()
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)
    readback = observer.native_delete(RUN, 'LMS Enrollment', 'enrollment-a')
    assert readback['writer_receipt_id'] == completed['writer_receipt_id']
    assert readback['native_cleanup_at_ms'] == completed['native_cleanup_at_ms']


@pytest.mark.parametrize('change', ['snapshot', 'digest', 'owner', 'window', 'expired'])
def test_tampering_rebinding_and_expiry_never_consume_intent(site, cleanup, monkeypatch, change):
    observer, _ = cleanup
    observer.bind_cleanup(RUN, 'LMS Enrollment', 'enrollment-a')
    row = next(iter(site.rows[site.storage.INBOX].values()))
    if change == 'snapshot':
        value = json.loads(row['creation_metadata_json']); value['snapshot']['resource']['name'] = 'other'
        row['creation_metadata_json'] = json.dumps(value)
    elif change == 'digest': row['payload_digest'] = '0' * 64
    elif change == 'owner': site.rows['LMS Enrollment']['enrollment-a']['member'] = B
    elif change == 'window': observer.run(RUN)['expires_at_ms'] += 1
    else: monkeypatch.setattr(site.storage, 'now_ms', lambda: site.f.conf['assistant_acceptance_runs'][RUN]['expires_at_ms'])
    if change == 'expired':
        with pytest.raises(PermissionError): observer.cleanup_intent(RUN, 'LMS Enrollment', 'enrollment-a')
    else:
        with pytest.raises(PermissionError): observer.cleanup_deleting(site.f.get_doc('LMS Enrollment', 'enrollment-a'))
    assert not observer.rows('acceptance-delete')


@pytest.mark.parametrize('field,value', [('resource', {}), ('writer_fenced', False), ('producers_drained', False),
    ('vector_count', 1), ('text_count', False), ('intent_sha256', 'b' * 64), ('writer_cleanup_at_ms', 0)])
def test_valid_signature_cannot_acknowledge_wrong_resource_or_incomplete_writer_cleanup(site, cleanup, field, value):
    observer, signer = cleanup
    observed = bind_delete(site, observer, 'LMS Enrollment', 'enrollment-a')
    item = writer_frame(site, observer, signer, observed)
    item['observation']['payload'][field] = value
    item['signature'] = base64.b64encode(signer.sign(b'acceptance-observation-v2\0' + observer.cleanup_bytes(item['observation']))).decode()
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', item)
    assert not observer.rows('acceptance-cleaned')


def test_forged_writer_signature_refused_and_current_operator_required(site, cleanup):
    observer, signer = cleanup
    observed = bind_delete(site, observer, 'File', 'temporary')
    item = copy.deepcopy(writer_frame(site, observer, signer, observed))
    item['signature'] = base64.b64encode(b'x' * 64).decode()
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, 'File', 'temporary', item)
    site.f.session.user = A
    with pytest.raises(PermissionError): observer.bind_cleanup(RUN, 'LMS Enrollment', 'enrollment-a')
    with pytest.raises(PermissionError): observer.acceptance_chain(source_id='temporary', source_revision='File', kind='native_delete', run_id=RUN)


def test_creation_filters_foreign_and_old_files_and_hooks_are_registered(site, cleanup):
    observer, _ = cleanup
    doc = site.f.get_doc('File', 'temporary')
    doc.attached_to_name = 'foreign'
    observer.cleanup_created(doc)
    assert not observer.rows('acceptance-cleanup')
    with pytest.raises(PermissionError): observer.bind_cleanup(RUN, 'File', 'PDF')
    hooks = runpy.run_path(str(Path(observer.__file__).with_name('hooks.py')))
    for doctype in ('File', 'LMS Enrollment'):
        assert 'raven_chat_bridge.commissioning.cleanup_created' in hooks['doc_events'][doctype]['after_insert']
        assert 'raven_chat_bridge.commissioning.cleanup_deleting' in hooks['doc_events'][doctype]['on_trash']
    assert importlib.import_module('raven_chat_bridge.commissioning') is observer


def test_file_cleanup_binds_every_catalog_version_and_preserves_unrelated_vaults(site, cleanup, monkeypatch):
    observer, signer = cleanup
    models = importlib.import_module('raven_chat_bridge.v2_models')
    resources = []
    for version, state in ((1, 'retired'), (2, 'pending')):
        resource = models.AcademicTuple(site='university.invalid', resource_id='file-v' + str(version), resource_version=version,
            course_id='course-a', lesson_id='lesson-a', placement_id='placement-a', semester_id='semester-a')
        resources.append(resource.model_dump(mode='json'))
        event = models.CatalogEvent(event_id='catalog-' + str(version), idempotency_key=str(version) * 64,
            catalog=models.CatalogVersion(catalog_id='catalog-' + str(version), catalog_version=version, resource=resource,
                source_digest='a' * 64, byte_length=1, page_count=1, upload_id='upload-' + str(version), part_count=1, generation=version))
        site.put(site.storage.OUTBOX, 'catalog-' + str(version), site='university.invalid', event_type='catalog',
            source_id='temporary', state=state, payload_json=event.model_dump_json())
    for name, deps in (('dependent', resources), ('unrelated', [{'resource_id': 'unrelated'}])):
        site.put(site.storage.VAULT, name, site='university.invalid', owner_pseudonym='owner-a', job_id=name,
            manifest_json=json.dumps({'dependencies': [{'resource': resource} for resource in deps]}))
    observed = bind_delete(site, observer, 'File', 'temporary')
    assert observed['resources'] == resources and observed['vault_count'] == 1
    frame = writer_frame(site, observer, signer, observed)
    with pytest.raises(PermissionError): observer.purge_delete_vaults(RUN, 'File', 'temporary', frame)
    for resource in resources:
        site.put(site.storage.TOMBSTONE, resource['resource_id'], site='university.invalid', scope_id=resource['resource_id'])
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    assert observer.purge_delete_vaults(RUN, 'File', 'temporary', frame)['vault_count'] == 0
    assert set(site.rows[site.storage.VAULT]) == {'unrelated'}


def test_enrollment_cleanup_only_erases_that_principal_run_derivatives(site, cleanup, monkeypatch):
    observer, signer = cleanup
    for suffix, owner in (('a', A), ('b', B)):
        site.put(site.storage.INBOX, 'source-' + suffix, site='university.invalid', record_kind='acceptance-hold',
            cursor=RUN, job_id='job-' + suffix, stream_owner=site.policy.opaque('owner', owner))
        site.put(site.storage.VAULT, 'vault-' + suffix, site='university.invalid', job_id='job-' + suffix,
            owner_pseudonym=site.policy.opaque('owner', owner), manifest_json='{"dependencies": []}')
    site.put(site.storage.INBOX, 'baseline-source', site='university.invalid', record_kind='acceptance-source',
        cursor=RUN, job_id='baseline-job', stream_owner=site.policy.opaque('owner', A))
    site.put(site.storage.VAULT, 'baseline-vault', site='university.invalid', job_id='baseline-job',
        owner_pseudonym=site.policy.opaque('owner', A), manifest_json='{"dependencies": []}')
    observed = bind_delete(site, observer, 'LMS Enrollment', 'enrollment-a')
    frame = writer_frame(site, observer, signer, observed)
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    assert observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)['vault_count'] == 0
    assert set(site.rows[site.storage.VAULT]) == {'vault-b', 'baseline-vault'}
    site.put(site.storage.INBOX, 'new-source', site='university.invalid', record_kind='acceptance-hold',
        cursor=RUN, job_id='new-job', stream_owner=site.policy.opaque('owner', A))
    site.put(site.storage.VAULT, 'new-vault', site='university.invalid', job_id='new-job',
        owner_pseudonym=site.policy.opaque('owner', A), manifest_json='{"dependencies": []}')
    assert observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)['vault_count'] == 0
    assert set(site.rows[site.storage.VAULT]) == {'vault-b', 'baseline-vault', 'new-vault'}
    assert not site.rows.get(site.storage.TOMBSTONE)  # Shared course vectors are not an enrollment purge scope.


def test_commissioning_prebinds_initial_enrollments_without_resetting_baseline(site, cleanup):
    observer, _ = cleanup
    before = dict(site.rows['LMS Enrollment'])
    hooks = runpy.run_path(str(Path(observer.__file__).with_name('hooks.py')))
    site.f.get_hooks = lambda key, default: hooks.get(key, default)
    first = observer.commission_delete(RUN)
    assert first == observer.commission_delete(RUN)
    assert first['hooks'] == ['purge', 'delete'] and len(first['intent_ids']) == 2
    assert site.rows['LMS Enrollment'] == before and not observer.rows('acceptance-errors')
    site.put('LMS Enrollment', 'ambiguous', course='C', member=A)
    with pytest.raises(PermissionError): observer.commission_delete(RUN)
