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
