# ruff: noqa: F811 -- imported pytest fixture
"""Commissioned submissions must obey the production Inbox unique indexes."""
import importlib
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from bridge.tests.test_acceptance_collectors import RUN, arm, callbacks
from bridge.tests.test_delete_completion import _constrained_inbox, writer_frame
from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A
from bridge.tests.v2_double import site as site


def test_first_commissioned_submit_does_not_collide_with_source_mapping(site, monkeypatch):
    db = _constrained_inbox(site, monkeypatch)
    try:
        observer = arm(site)
        callbacks(site)
        control = importlib.import_module('raven_chat_bridge.control')
        event = control.submit(question_outbox(site))
        site.f.db.commit()
        assert observer.source(event.job.binding) is not None
        assert [item['payload']['status'] for item in observer.status(event.job.binding)['events']] == ['received']
    finally:
        db.close()


def test_status_holds_edits_delivery_and_actual_cleanup_share_one_source(site, cleanup, tmp_path, monkeypatch):
    observer, signer = cleanup
    db = site.delete_receipt_db
    callbacks(site)
    site.f.session.user = A
    site.rows['Raven Message']['q-a']['modified'] = site.storage.utc(site.storage.now_ms())
    vault, control, models, _, result, job = sealed(site, tmp_path)
    # Put this source at the first commissioned scope barrier (ordinal 3).
    for ordinal in (1, 2):
        name = 'previous-' + str(ordinal)
        site.storage.insert(site.storage.INBOX, name, site='university.invalid', record_kind='acceptance-source',
            event_id=name, cursor=RUN, stream_owner=result.binding.owner_pseudonym, fence=ordinal)
    bindings = []
    for revision in range(2):
        if revision:
            source = site.rows['Raven Message']['q-a']
            source.update(modified=source['modified'] + timedelta(microseconds=1), text='<p>edited question</p>')
            site.events.enqueue_edited_student_message(site.f.get_doc('Raven Message', 'q-a'))
            job = max(site.rows[site.storage.OUTBOX].values(), key=lambda row: row.get('source_revision') or 0)
            vault, control, models, _, result, job = sealed(site, tmp_path, job=job,
                result_id='result-edit', checkpoint_id='generation-edit')
        submitted = control.submit(job)
        binding = submitted.job.binding
        bindings.append(binding)
        stage = 'text-rerank' if revision else 'scope'
        assert observer.hold(binding, stage, 'held-' + str(revision)) is True
        assert observer.hold(binding, stage, 'held-' + str(revision)) is True
        site.f.db.commit()
        # The queued backend states project to received; duplicate submissions
        # and accepted/claimed events must not allocate another status sequence.
        assert control.submit(job).job.binding == binding
        for sequence, state in enumerate(('accepted', 'claimed', 'searching', 'generating'), start=1):
            event = models.JobStatus(event_id=f'status-{revision}-{sequence}', binding=binding, status=state, sequence=sequence)
            assert control._status_event(event, job) is True
            site.f.db.commit()
        vault.store_result(result, job)
        site.f.db.commit()
        vault.store_result(result, job)
        status = observer.status(binding)
        assert [item['payload']['status'] for item in status['events']] == ['received', 'searching', 'generating', 'ready']
        assert [item['payload']['sequence'] for item in status['events']] == [1, 2, 3, 4]
        assert all(item['payload']['source_id'] == 'q-a' for item in status['events'])
    assert bindings[0].job_id != bindings[1].job_id
    assert bindings[0].source_revision != bindings[1].source_revision
    assert db.execute("SELECT COUNT(*) FROM inbox WHERE record_kind='acceptance-hold'").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM inbox WHERE record_kind='acceptance-status'").fetchone()[0] == 8
    assert db.execute("SELECT COUNT(*) FROM inbox WHERE native_source_id='q-a' AND result_id IS NOT NULL").fetchone()[0] == 0
    # Delete the source owner's actual native enrollment and finish the signed
    # writer/native cleanup protocol, retaining all prior status/receipt rows.
    site.f.session.user = 'operator'
    doc = site.f.get_doc('LMS Enrollment', 'enrollment-a')
    observer.bind_cleanup(RUN, doc.doctype, doc.name)
    observer.mutation(doc, 'on_trash')
    observer.cleanup_deleting(doc, 'on_trash')
    del site.rows[doc.doctype][doc.name]
    # Preserve the real native revocation verdict before derivative cleanup.
    for binding, stage in zip(bindings, ('scope', 'text-rerank'), strict=True):
        observer.decided(binding, stage, 'deny')
        assert observer.barrier(binding, stage, 'grounded')['decision'] == 'refused'
    site.f.db.commit()
    observed = observer.native_delete(RUN, doc.doctype, doc.name)
    assert set(observed['job_ids']) == {binding.job_id for binding in bindings}
    frame = writer_frame(site, observer, signer, observed)
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    assert observer.purge_delete_vaults(RUN, 'LMS Enrollment', 'enrollment-a', frame)['vault_count'] == 0
    receipts = list(db.execute('SELECT record_kind, result_id FROM inbox WHERE result_id IS NOT NULL ORDER BY record_kind, result_id'))
    assert receipts == [('acceptance-cleaned', observed['intent_id'] + ':cleaned'),
        ('acceptance-delete', observed['intent_id'] + ':delete'), ('receipt', 'result-1'), ('receipt', 'result-edit')]
    with pytest.raises(sqlite3.IntegrityError):
        site.storage.insert(site.storage.INBOX, 'duplicate-result', site='university.invalid', record_kind='receipt',
            event_id='duplicate-result', result_id='result-1', fence=0)
    assert db.execute("SELECT COUNT(*) FROM inbox WHERE record_kind='acceptance-status'").fetchone()[0] == 8


def test_post_sync_patch_migrates_legacy_rows_idempotently_and_keeps_receipts(site, monkeypatch):
    db = _constrained_inbox(site, monkeypatch)
    try:
        provisioning = importlib.import_module('raven_chat_bridge.provisioning')
        monkeypatch.setattr(site.f.db, 'sql', lambda query, params=(): db.execute(query.replace(
            '`tabAssistant Inbox Receipt`', 'inbox').replace('%s', '?'), params).fetchall())
        provisioning.migrate_inbox_identifiers()  # A freshly synchronized site has no legacy rows.
        provisioning.migrate_inbox_identifiers()
        legacy = [('acceptance-source', 'source'), ('acceptance-status', 'status'), ('acceptance-hold', 'hold'),
            ('acceptance-resource', 'catalog'), ('receipt', 'result'), ('acceptance-delete', 'delete'),
            ('acceptance-cleaned', 'cleaned'), ('unrelated', 'other')]
        for kind, identifier in legacy:
            db.execute('INSERT INTO inbox (name,site,record_kind,event_id,result_id) VALUES (?,?,?,?,?)',
                (identifier, 'university.invalid', kind, identifier, identifier))
        # A second tenant and rows already using the new columns are also safe.
        db.execute("INSERT INTO inbox (name,site,record_kind,event_id,result_id) VALUES ('tenant-b','other.invalid','acceptance-source','tenant-b','source')")
        db.execute("INSERT INTO inbox (name,site,record_kind,event_id,native_source_id) VALUES ('new','university.invalid','acceptance-source','new','source')")
        db.execute("INSERT INTO inbox (name,site,record_kind,event_id,result_id,native_source_id) VALUES ('matching','other.invalid','acceptance-status','matching','matching-source','matching-source')")
        provisioning.migrate_inbox_identifiers()
        migrated = list(db.execute('SELECT name,native_source_id,catalog_outbox_id,result_id FROM inbox ORDER BY name'))
        provisioning.migrate_inbox_identifiers()
        assert list(db.execute('SELECT name,native_source_id,catalog_outbox_id,result_id FROM inbox ORDER BY name')) == migrated
        for kind, identifier in legacy:
            actual = db.execute('SELECT native_source_id,catalog_outbox_id,result_id FROM inbox WHERE name=?', (identifier,)).fetchone()
            assert actual == ((identifier, None, None) if kind in ('acceptance-source', 'acceptance-status', 'acceptance-hold')
                else (None, identifier, None) if kind == 'acceptance-resource' else (None, None, identifier))
        assert db.execute("SELECT native_source_id,result_id FROM inbox WHERE name='tenant-b'").fetchone() == ('source', None)
        assert db.execute("SELECT native_source_id,result_id FROM inbox WHERE name='new'").fetchone() == ('source', None)
        assert db.execute("SELECT native_source_id,result_id FROM inbox WHERE name='matching'").fetchone() == ('matching-source', None)
        # The old unique result index survives migration and remains enforced.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO inbox (name,site,record_kind,event_id,result_id) VALUES ('replay','university.invalid','receipt','replay','result')")
        patches = Path(provisioning.__file__).with_name('patches.txt').read_text()
        assert patches.index('[post_model_sync]') < patches.index('provisioning.migrate_inbox_identifiers')
    finally:
        db.close()


@pytest.mark.parametrize('kind,field', [('acceptance-source', 'native_source_id'), ('acceptance-resource', 'catalog_outbox_id')])
def test_schema_patch_refuses_conflicting_identifiers_without_erasing_them(site, monkeypatch, kind, field):
    db = _constrained_inbox(site, monkeypatch)
    try:
        db.execute(f'INSERT INTO inbox (name,site,record_kind,event_id,result_id,{field}) VALUES (?,?,?,?,?,?)',
            ('conflict', 'university.invalid', kind, 'conflict', 'legacy-id', 'different-id'))
        provisioning = importlib.import_module('raven_chat_bridge.provisioning')
        monkeypatch.setattr(site.f.db, 'sql', lambda query, params=(): db.execute(query.replace(
            '`tabAssistant Inbox Receipt`', 'inbox').replace('%s', '?'), params).fetchall())
        with pytest.raises(ValueError, match='Assistant Inbox identifier conflict'):
            provisioning.migrate_inbox_identifiers()
        assert db.execute(f'SELECT result_id,{field} FROM inbox WHERE name=?', ('conflict',)).fetchone() == ('legacy-id', 'different-id')
    finally:
        db.close()
