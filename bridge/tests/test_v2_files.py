# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Bounded catalog, resumable raw file parts, and durable deletion fences."""
import importlib
import json
import time

import pytest
from pypdf import PdfWriter

from bridge.tests.v2_double import site as site  # noqa: F401
from infrastructure.production.dr import journal_state


def catalog(site, monkeypatch, tmp_path):
    files = importlib.import_module('raven_chat_bridge.files')
    read = importlib.import_module('raven_chat_bridge.lms_read')
    site.f.conf['raven_chat_bridge_lms_sync_principal'] = 'indexer'
    site.put('User', 'indexer', enabled=1, user_type='System User')
    site.put('Has Role', 'index-role', parent='indexer', role='Instructor')
    pdf = tmp_path / 'lecture.pdf'
    writer = PdfWriter(); writer.add_blank_page(width=100, height=100)
    with pdf.open('wb') as stream: writer.write(stream)
    monkeypatch.setattr(read, '_readable_lesson', lambda lesson: ({'name': lesson}, 'C', 'CH'))
    monkeypatch.setattr(read, '_lesson_attachments', lambda row, **kw: [({'size': pdf.stat().st_size, 'content_type': 'application/pdf'}, str(pdf))])
    files.reconcile()
    row = next(r for r in site.rows[site.storage.OUTBOX].values() if r['event_type'] == 'catalog')
    return files, files.CatalogEvent.model_validate_json(row['payload_json']), row


def test_catalog_has_exact_pseudonymous_tuple_no_file_names_or_urls(site, monkeypatch, tmp_path):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    raw = event.model_dump_json()
    assert 'lecture.pdf' not in raw and '/private/' not in raw and 'student-a@' not in raw
    assert event.catalog.part_count == 1 and event.catalog.page_count == 1
    assert event.catalog.resource == site.policy.resources(None, 'C')[0][0]


def test_file_retry_resumes_part_and_rechecks_full_tuple(site, monkeypatch, tmp_path):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    leader = 'files-leader'
    stream = files.control._stream(None, None, 'library-admin', leader)
    sent = []
    monkeypatch.setattr(files.transport, 'put_part', lambda part, content: sent.append((part, content)))
    monkeypatch.setattr(files, '_ack', lambda event: sent.append(event))
    files._upload(row, event, stream, leader, time.monotonic() + 5)
    assert sent[0][0].digest == files.sha256(sent[0][1]) and sent[1].type == 'upload-complete'
    assert row['state'] == 'complete' and row['attempt_count'] == 1
    site.f.conf['assistant_course_semesters']['C'] = 'changed'
    row['attempt_count'] = 0
    with pytest.raises(PermissionError): files._upload(row, event, stream, leader, time.monotonic() + 5)


def test_tombstone_is_fsynced_outside_rollback_and_never_reactivates(site, monkeypatch, tmp_path):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    journal = tmp_path / 'tombstones.jsonl'
    site.f.conf['assistant_tombstone_journal_file'] = str(journal)
    site.f.db.commit()
    files._tombstone(event.catalog)
    recorded = json.loads(journal.read_text())
    assert recorded['tombstone']['resource_id'] == event.catalog.resource.resource_id
    assert next(iter(site.rows[site.storage.TOMBSTONE].values()))['state'] == 'deleting'
    site.f.db.rollback()
    assert not site.rows.get(site.storage.TOMBSTONE) and journal.exists()
    # Journal replay is a restore precondition owned by WP6; it cannot roll back
    # with the native transaction, even if the worker crashed before commit.


def test_private_raven_file_notice_cannot_enter_academic_queue(site):
    notify = importlib.import_module('raven_chat_bridge.lms_sync_notify')
    site.f.conf['assistant_library_push_enabled'] = True
    doc = site.Doc(doctype='File', name='private', attached_to_doctype='Raven Message', modified=site.rows['File']['PDF']['modified'])
    notify.enqueue_lms_file_notice(doc)
    assert not site.rows.get(site.storage.OUTBOX)


def test_native_notice_is_tiny_and_uses_only_dedicated_files_worker(site):
    notify = importlib.import_module('raven_chat_bridge.lms_sync_notify')
    site.f.conf['assistant_library_push_enabled'] = True
    notify.enqueue_lms_file_notice(site.f.get_doc('File', 'PDF'))
    row = next(iter(site.rows[site.storage.OUTBOX].values()))
    assert len(json.dumps(row, default=str).encode()) <= 2048 and row['event_type'] == 'library-notice'
    assert not any(item[0] == 'enqueue' for item in site.trace)
    control = importlib.import_module('raven_chat_bridge.control'); control.tick()
    queues = {item[2]['queue'] for item in site.trace if item[0] == 'enqueue'}
    assert queues == {'ai_chat', 'assistant_files'}


def test_unpublish_republish_uses_new_resource_identity_without_reviving_tombstone(site, monkeypatch, tmp_path):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    journal = tmp_path / 'tombstones.jsonl'; site.f.conf['assistant_tombstone_journal_file'] = str(journal)
    course = site.f.get_doc('LMS Course', 'C')
    course._before = site.f.get_doc('LMS Course', 'C'); course.published = 0
    site.policy.mutation(course, 'before_save')
    site.rows['LMS Course']['C']['published'] = 0
    files.reconcile()
    assert next(iter(site.rows[site.storage.TOMBSTONE].values()))['scope_id'] == event.catalog.resource.resource_id
    course._before = site.f.get_doc('LMS Course', 'C'); course.published = 1
    site.policy.mutation(course, 'before_save')
    site.rows['LMS Course']['C']['published'] = 1
    new_resource = site.policy.resources(None, 'C')[0][0]
    assert new_resource.resource_id != event.catalog.resource.resource_id
    files.reconcile()
    assert len([r for r in site.rows[site.storage.OUTBOX].values() if r['event_type'] == 'catalog']) == 2


def test_native_tombstone_journal_uses_contiguous_dr_sequences(site, monkeypatch, tmp_path):
    files, event, _row = catalog(site, monkeypatch, tmp_path)
    journal = tmp_path / 'tombstones.jsonl'
    site.f.conf['assistant_tombstone_journal_file'] = str(journal)
    files._tombstone(event.catalog)
    site.f.db.rollback()
    files._tombstone(event.catalog)
    records = [json.loads(line) for line in journal.read_bytes().splitlines()]
    assert [record['sequence'] for record in records] == [1, 2]
    assert all(record['resource_ref'] == event.catalog.resource.resource_id for record in records)
    assert journal_state(tmp_path)['sequence'] == 2


# Portable native metadata fixture: these are not University/live acceptance.
def probe_pair(site, monkeypatch, tmp_path):
    files = importlib.import_module('raven_chat_bridge.files')
    read = importlib.import_module('raven_chat_bridge.lms_read')
    site.f.conf['raven_chat_bridge_lms_sync_principal'] = 'indexer'
    site.put('User', 'indexer', enabled=1, user_type='System User')
    site.put('Has Role', 'index-role', parent='indexer', role='Instructor')
    bad = tmp_path / 'bad.pdf';bad.write_bytes(b'%PDF invalid')
    good = tmp_path / 'good.pdf'
    writer = PdfWriter();writer.add_blank_page(width=100, height=100)
    with good.open('wb') as stream:writer.write(stream)
    site.put('File', 'PDF-GOOD', modified=site.rows['File']['PDF']['modified'], file_url='/private/files/good.pdf',
             file_name='good.pdf', attached_to_doctype='Course Lesson', attached_to_name='L1', attached_to_field='content')
    paths = {'PDF': bad, 'PDF-GOOD': good}
    monkeypatch.setattr(read, '_readable_lesson', lambda lesson: ({'name': lesson}, 'C', 'CH'))
    monkeypatch.setattr(read, '_lesson_attachments', lambda row, only=None: [({'size': paths[only].stat().st_size,
        'content_type': 'application/pdf'}, str(paths[only]))])
    site.f.db.commit()
    return files, paths


def probes(site):
    return [r for r in site.rows.get(site.storage.OUTBOX, {}).values() if r['event_type'] == 'pdf-probe']


def test_refused_pdf_does_not_block_valid_catalog_and_existing_upload(site, monkeypatch, tmp_path):
    files, old_event, old_row = catalog(site, monkeypatch, tmp_path)
    old_path = tmp_path / 'lecture.pdf'
    files, paths = probe_pair(site, monkeypatch, tmp_path)
    # The old authorized catalog remains identical; the additional bad File precedes a new valid File.
    paths['PDF'] = old_path
    site.put('File', 'PDF-BAD', modified=site.rows['File']['PDF']['modified'], file_url='/private/files/bad.pdf',
             file_name='bad.pdf', attached_to_doctype='Course Lesson', attached_to_name='L1', attached_to_field='content')
    paths['PDF-BAD'] = tmp_path / 'bad.pdf'
    site.f.db.commit()
    original_resources = site.policy.resources
    monkeypatch.setattr(site.policy, 'resources', lambda *a: sorted(original_resources(*a), key=lambda item: {'PDF': 0, 'PDF-BAD': 1, 'PDF-GOOD': 2}[item[1]]))
    def count(stream):
        if stream.name.endswith('bad.pdf'):raise files.PdfProbeRefusal('pdf_invalid')
        return 1
    monkeypatch.setattr(files, '_page_count', count)
    sent=[]
    monkeypatch.setattr(files.transport, 'put_part', lambda part, content: sent.append(part))
    monkeypatch.setattr(files, '_ack', lambda event: sent.append(event))
    site.f.conf['assistant_library_push_enabled'] = True
    files.pump()
    rows=list(site.rows[site.storage.OUTBOX].values())
    assert next(r for r in rows if r['name']==old_row['name'])['state']=='complete'
    assert any(r['event_type']=='catalog' and r['source_id']=='PDF-GOOD' and r['state']=='complete' for r in rows)
    assert not any(r['event_type']=='catalog' and r.get('source_id')=='PDF-BAD' for r in rows)
    refused=[r for r in probes(site) if r['state']=='probe_refused']
    assert len(refused)==1 and refused[0]['last_code']=='pdf_invalid'
    assert sent and all(getattr(event, 'type', None) != 'pdf-probe' for event in sent)
    assert 'bad.pdf' not in refused[0]['payload_json'] and len(refused[0]['payload_json'].encode())<=2048
    site.f.db.rollback()
    assert any(r['state']=='probe_refused' for r in probes(site))


def test_timeout_backoff_is_durable_bounded_and_not_index_ready(site, monkeypatch, tmp_path):
    files, paths=probe_pair(site, monkeypatch, tmp_path)
    # One resource only, to make per-version retry count explicit.
    del site.rows['File']['PDF-GOOD'];site.f.db.commit()
    now=[1_800_000_000_000];calls=[]
    monkeypatch.setattr(site.storage, 'now_ms', lambda:now[0])
    def timeout(stream):calls.append(stream.name);raise files.PdfProbeRefusal('pdf_timeout')
    monkeypatch.setattr(files, '_page_count', timeout)
    files.reconcile();row=probes(site)[0]
    assert row['state']=='probe_retry' and row['attempt_count']==1
    assert site.storage.milliseconds(row['next_attempt_at'])==now[0]+60_000
    site.f.db.rollback();files.reconcile();assert len(calls)==1
    now[0]+=60_001;files.reconcile();row=probes(site)[0]
    assert row['attempt_count']==2 and site.storage.milliseconds(row['next_attempt_at'])==now[0]+300_000
    now[0]+=300_001;files.reconcile();row=probes(site)[0]
    assert row['state']=='probe_refused' and row['attempt_count']==3
    files.reconcile();assert len(calls)==3
    assert not any(r['event_type']=='catalog' for r in site.rows[site.storage.OUTBOX].values())
    # New bytes get a different probe identity; old refusal is never a cached allow/deny for the replacement.
    paths['PDF'].write_bytes(b'%PDF changed')
    monkeypatch.setattr(files, '_page_count', lambda stream:1)
    files.reconcile()
    assert {r['state'] for r in probes(site)}=={'probe_refused','probe_validated'}
    assert any(r['event_type']=='catalog' for r in site.rows[site.storage.OUTBOX].values())


def test_probe_authority_and_storage_failures_are_not_file_refusals(site, monkeypatch, tmp_path):
    files, paths=probe_pair(site, monkeypatch, tmp_path)
    monkeypatch.setattr(files, '_page_count', lambda stream:1)
    insert=site.storage.insert
    def failed_insert(doctype, name, **values):
        if values.get('event_type')=='pdf-probe':raise OSError('synthetic storage unavailable')
        return insert(doctype,name,**values)
    monkeypatch.setattr(site.storage,'insert',failed_insert)
    with pytest.raises(OSError):files.reconcile()
    assert not probes(site)
    monkeypatch.setattr(site.policy,'resources',lambda *a:(_ for _ in ()).throw(PermissionError('authority unavailable')))
    with pytest.raises(PermissionError):files.reconcile()
    assert not probes(site)


@pytest.mark.parametrize('returncode,stdout,code',[(20,b'', 'pdf_invalid'),(21,b'', 'pdf_encrypted'),(22,b'', 'pdf_page_limit')])
def test_expected_child_protocol_refusal_only(site, monkeypatch, returncode, stdout, code):
    from types import SimpleNamespace
    files=importlib.import_module('raven_chat_bridge.files')
    monkeypatch.setattr(files.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=returncode,stdout=stdout))
    with pytest.raises(files.PdfProbeRefusal) as got:files._page_count(None)
    assert got.value.code==code


@pytest.mark.parametrize('returncode,stdout',[(1,b''),(-9,b''),(0,b'bad'),(0,b'201'),(0,b'12345')])
def test_unknown_child_or_environment_failure_aborts(site, monkeypatch, returncode, stdout):
    from types import SimpleNamespace
    files=importlib.import_module('raven_chat_bridge.files')
    monkeypatch.setattr(files.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=returncode,stdout=stdout))
    with pytest.raises(RuntimeError):files._page_count(None)


def test_child_timeout_is_classified_without_exception_text(site, monkeypatch):
    files=importlib.import_module('raven_chat_bridge.files')
    def timeout(*a,**kw):raise files.subprocess.TimeoutExpired(['synthetic'],3,stderr='private canary')
    monkeypatch.setattr(files.subprocess,'run',timeout)
    with pytest.raises(files.PdfProbeRefusal) as got:files._page_count(None)
    assert str(got.value)=='pdf_timeout' and 'private canary' not in str(got.value)


def test_real_isolated_parser_invalid_encrypted_and_page_limit(site, tmp_path):
    files=importlib.import_module('raven_chat_bridge.files')
    invalid=tmp_path/'invalid.pdf';invalid.write_bytes(b'%PDF invalid')
    encrypted=tmp_path/'encrypted.pdf'
    writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.encrypt('SYNTHETIC-ONLY')
    with encrypted.open('wb') as stream:writer.write(stream)
    oversized=tmp_path/'pages.pdf';writer=PdfWriter()
    for _ in range(201):writer.add_blank_page(width=100,height=100)
    with oversized.open('wb') as stream:writer.write(stream)
    for path,code in ((invalid,'pdf_invalid'),(encrypted,'pdf_encrypted'),(oversized,'pdf_page_limit')):
        with path.open('rb') as stream, pytest.raises(files.PdfProbeRefusal) as got:files._page_count(stream)
        assert got.value.code==code



def test_refusal_of_changed_bytes_is_never_saved_under_initial_digest(site, monkeypatch, tmp_path):
    files, paths = probe_pair(site, monkeypatch, tmp_path)
    initial_digest = files.hashlib.sha256(paths['PDF'].read_bytes()).hexdigest()
    def changed_refusal(stream):
        # Initial hash saw A; the parser descriptor now sees B and refuses it.
        paths['PDF'].write_bytes(b'%PDF different bytes B')
        stream.seek(0)
        assert stream.read() == b'%PDF different bytes B'
        raise files.PdfProbeRefusal('pdf_invalid')
    monkeypatch.setattr(files, '_page_count', changed_refusal)
    with pytest.raises(PermissionError):
        files.reconcile()
    assert not probes(site)
    assert not any(initial_digest in row.get('payload_json', '') for row in site.rows.get(site.storage.OUTBOX, {}).values())
