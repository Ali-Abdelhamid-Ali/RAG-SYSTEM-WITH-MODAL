# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Bounded catalog, resumable raw file parts, and durable deletion fences."""
import importlib
import json
import os
import time
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from bridge.tests.file_byte_fixtures import disk_content
from bridge.tests.file_byte_fixtures import file_payload as file_payload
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


def test_native_hash_and_upload_preserve_file_bytes(site, tmp_path, file_payload):
    files = importlib.import_module('raven_chat_bridge.files')
    read = importlib.import_module('raven_chat_bridge.lms_read')
    path = tmp_path / 'source'
    path.write_bytes(file_payload)
    content = disk_content(path, encodings=[])
    assert isinstance(content, bytes) and content == file_payload
    digest = files.sha256(file_payload)
    assert read._sha256_file(str(path), len(file_payload)) == digest
    version = SimpleNamespace(byte_length=len(file_payload), source_digest=digest)
    uploaded = files._snapshot_part(path, version, 0)
    assert isinstance(uploaded, bytes) and uploaded == file_payload
    assert files.sha256(uploaded) == digest
    if file_payload.startswith(b'%PDF'):
        # The isolated parser consumes the same binary stream as catalog hashing.
        with path.open('rb') as stream:
            assert files._page_count(stream) == 1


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


def test_snapshot_captures_first_middle_and_tail_parts_in_one_pass(site, tmp_path):
    files = importlib.import_module('raven_chat_bridge.files')
    content = b'a' * 1_048_576 + b'b' * 1_048_576 + b'tail'
    path = tmp_path / 'parts.pdf'
    path.write_bytes(content)
    version = SimpleNamespace(byte_length=len(content), source_digest=files.sha256(content))
    for number in range(3):
        assert files._snapshot_part(path, version, number) == content[number * 1_048_576:(number + 1) * 1_048_576]


def test_same_size_mutation_with_restored_mtime_sends_no_part(site, monkeypatch, tmp_path):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    path = tmp_path / 'lecture.pdf'
    stamp = path.stat()
    path.write_bytes(b'x' * stamp.st_size)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    monkeypatch.setattr(files.transport, 'put_part', lambda *_: pytest.fail('mutated bytes sent'))
    with pytest.raises(PermissionError):
        files._upload(row, event, None, None, time.monotonic() + 5)
    assert row['attempt_count'] == 0 and row['state'] == 'pending'


@pytest.mark.parametrize('mutation', ['same_size', 'truncate', 'grow'])
def test_mutation_during_snapshot_is_refused_before_send(site, monkeypatch, tmp_path, mutation):
    files, event, row = catalog(site, monkeypatch, tmp_path)
    path = tmp_path / 'lecture.pdf'
    original_open = open

    class MutatingReader:
        def __enter__(self):
            self.source = original_open(path, 'rb')
            return self

        def __exit__(self, *args):
            self.source.close()

        def fileno(self):
            return self.source.fileno()

        def read(self, size):
            data = self.source.read(size)
            stamp = path.stat()
            with original_open(path, 'wb') as writer:
                writer.write(b'x' * (stamp.st_size + {'same_size': 0, 'truncate': -1, 'grow': 1}[mutation]))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return data  # Even an unchanged digest must not bypass the stat check.

    monkeypatch.setattr(files, 'open', lambda *_: MutatingReader(), raising=False)
    monkeypatch.setattr(files.transport, 'put_part', lambda *_: pytest.fail('unstable bytes sent'))
    with pytest.raises(PermissionError):
        files._upload(row, event, None, None, time.monotonic() + 5)
    assert row['attempt_count'] == 0


def test_snapshot_never_rereads_after_hashing(site, monkeypatch, tmp_path):
    files = importlib.import_module('raven_chat_bridge.files')
    path = tmp_path / 'stable.pdf'
    path.write_bytes(b'original')
    version = SimpleNamespace(byte_length=8, source_digest=files.sha256(b'original'))
    original_open = open
    reads = []

    class Reader:
        def __enter__(self):
            self.source = original_open(path, 'rb')
            return self

        def __exit__(self, *args):
            self.source.close()

        def fileno(self):
            return self.source.fileno()

        def read(self, size):
            reads.append(size)
            assert len(reads) == 1, 'snapshot reread after hashing'
            return self.source.read(size)

        def seek(self, *_):
            pytest.fail('snapshot sought after hashing')

    monkeypatch.setattr(files, 'open', lambda *_: Reader(), raising=False)
    assert files._snapshot_part(path, version, 0) == b'original'
    assert reads == [8]


@pytest.mark.parametrize('data', ['invalid', None, [], 7])
def test_malformed_editorjs_uses_native_legacy_body_fallback(site, data):
    read = importlib.import_module('raven_chat_bridge.lms_read')
    row = {'content': json.dumps({'blocks': [{'type': 'paragraph', 'data': data}]}), 'body': '<p>legacy text</p>'}
    assert read._lesson_body(row) == ('html', '<p>legacy text</p>')


def test_editorjs_keeps_valid_blocks_and_ignores_malformed_data(site):
    read = importlib.import_module('raven_chat_bridge.lms_read')
    blocks = [{'type': 'paragraph', 'data': 'invalid'}, {'type': 'paragraph', 'data': {'text': 'valid text'}}]
    assert read._lesson_body({'content': json.dumps({'blocks': blocks}), 'body': 'hidden legacy'}) == ('editorjs_text', 'valid text')
