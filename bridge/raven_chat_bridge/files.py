"""Dedicated resumable PDF/catalog/tombstone pump; no extraction on the bench."""
import fcntl
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import frappe

from . import config, control, lms_read, policy, storage, transport
from .v2_models import CatalogEvent, CatalogVersion, CompleteEvent, FilePart, Tombstone, TombstoneEvent, UploadComplete
from .v2_rules import canonical_json, idempotency_key, sha256

# Static, isolated metadata probe. No extraction, network, site config, keyring
# arguments, environment credentials, or exception output is passed to the child.
_PDF_PROBE = """
import resource, sys
resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
if sys.platform == 'linux':
    resource.setrlimit(resource.RLIMIT_AS, (268435456, 268435456))
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
from pypdf import PdfReader
from pypdf.errors import PdfReadError
try:
    reader = PdfReader(sys.stdin.buffer, strict=True)
    if reader.is_encrypted:
        raise SystemExit(21)
    count = len(reader.pages)
except (PdfReadError, ValueError, TypeError):
    raise SystemExit(20)
if not 1 <= count <= 200:
    raise SystemExit(22)
print(count)
"""


class PdfProbeRefusal(Exception):
    def __init__(self, code):
        if code not in ('pdf_invalid', 'pdf_encrypted', 'pdf_page_limit', 'pdf_timeout'):
            raise ValueError('pdf_probe_unavailable')
        self.code = code
        super().__init__(code)


def _page_count(stream):
    try:
        probe = subprocess.run([sys.executable, '-I', '-c', _PDF_PROBE], stdin=stream, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=3, check=False, close_fds=True, env={'PATH': os.defpath})
    except subprocess.TimeoutExpired:
        raise PdfProbeRefusal('pdf_timeout') from None
    expected = {20: 'pdf_invalid', 21: 'pdf_encrypted', 22: 'pdf_page_limit'}
    if probe.returncode in expected:
        raise PdfProbeRefusal(expected[probe.returncode])
    if probe.returncode or len(probe.stdout) > 4 or not probe.stdout.strip().isdigit():
        raise RuntimeError('pdf_probe_unavailable')
    count = int(probe.stdout)
    if not 1 <= count <= 200:
        raise RuntimeError('pdf_probe_unavailable')
    return count


def _probe_key(resource, digest):
    return storage.identity('pdf-probe', config.site(), resource.model_dump(mode='json'), resource.resource_version, digest)


def _probe_payload(resource, digest, size, pages=None):
    payload = {'resource': resource.model_dump(mode='json'), 'source_digest': digest, 'byte_length': size}
    if pages is not None:
        payload['page_count'] = pages
    raw = canonical_json(payload)
    if len(raw) > 2048:
        raise ValueError('pdf_probe_metadata_limit')
    return raw


def _checked_probe(row, resource, digest, size):
    if row is None:
        return None
    if (row['site'] != config.site() or row['purpose'] != 'library-admin' or row['event_type'] != 'pdf-probe'
            or type(row['attempt_count']) is not int or not 1 <= row['attempt_count'] <= 3
            or row['state'] not in ('probe_retry', 'probe_refused', 'probe_validated')):
        policy.deny()
    pages = None
    if row['state'] == 'probe_validated':
        payload = json.loads(row['payload_json'])
        pages = payload.get('page_count')
        if type(pages) is not int or not 1 <= pages <= 200 or row['last_code'] != 'pdf_probe_ok':
            policy.deny()
    elif row['last_code'] not in ('pdf_invalid', 'pdf_encrypted', 'pdf_page_limit', 'pdf_timeout'):
        policy.deny()
    if row['state'] == 'probe_retry' and (row['last_code'] != 'pdf_timeout' or row['attempt_count'] >= 3):
        policy.deny()
    raw = _probe_payload(resource, digest, size, pages)
    if row['payload_json'] != raw.decode() or row['payload_digest'] != sha256(raw):
        policy.deny()
    return row


def _current_resource(resource, file_name, courses):
    if (not any(item[0] == resource and item[1] == file_name
                for course in courses for item in policy.resources(None, course))
            or frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': resource.resource_id})):
        policy.deny()


def _save_probe(resource, file_name, courses, digest, size, previous_attempts, *, pages=None, refusal=None):
    storage.begin_fresh()
    key = _probe_key(resource, digest)
    with policy.gate():
        _current_resource(resource, file_name, courses)
        old = _checked_probe(storage.row(storage.OUTBOX, key, lock=True), resource, digest, size)
        if (old['attempt_count'] if old else 0) != previous_attempts:
            policy.deny()
        attempt = previous_attempts + 1
        state, code = 'probe_validated', 'pdf_probe_ok'
        delay = 0
        if refusal is not None:
            code = refusal.code
            state = 'probe_retry' if code == 'pdf_timeout' and attempt < 3 else 'probe_refused'
            delay = (60, 300)[attempt - 1] if state == 'probe_retry' else 0
        raw = _probe_payload(resource, digest, size, pages)
        values = dict(site=config.site(), event_id=key, purpose='library-admin', event_type='pdf-probe',
            idempotency_key=key, payload_digest=sha256(raw), payload_json=raw.decode(), state=state,
            attempt_count=attempt, next_attempt_at=storage.utc(storage.now_ms() + delay * 1000), fence=0, last_code=code)
        if old:
            storage.update(storage.OUTBOX, key, values)
        else:
            storage.insert(storage.OUTBOX, key, **values)
    # Never commit/close while a native policy gate is active.
    storage.release_connection()


def _queue(event, file_name=None):
    key = event.event_id
    if not frappe.db.exists(storage.OUTBOX, key):
        storage.insert(storage.OUTBOX, key, site=config.site(), event_id=key, purpose='library-admin', event_type=event.type,
            idempotency_key=event.idempotency_key, source_id=file_name, payload_digest=sha256(canonical_json(event.model_dump(mode='json'))),
            payload_json=event.model_dump_json(), state='pending', attempt_count=0,
            next_attempt_at=storage.utc(storage.now_ms()), fence=0)


def _journal(tombstone):
    """Append+fsync outside DB rollback before advancing deletion state.

    WP6 must preserve this journal across restores and replay before readers.
    Duplicate records on rollback are safe monotonic deletion fences.
    """
    path = Path(frappe.conf.get('assistant_tombstone_journal_file', ''))
    if not path.is_absolute():
        policy.deny()
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        sequence = 1
        with os.fdopen(os.dup(fd), 'rb') as stream:
            stream.seek(0)
            for line in stream:
                record = json.loads(line)
                if record.get('sequence') != sequence:
                    raise ValueError('journal_sequence_invalid')
                sequence += 1
        body = canonical_json({'site': config.site(), 'sequence': sequence,
            'resource_ref': tombstone.resource_id, 'tombstone': tombstone.model_dump(mode='json')})
        remaining = body + b'\n'
        while remaining:
            written = os.write(fd, remaining)
            if not written:
                raise OSError('journal_unavailable')
            remaining = remaining[written:]
        os.fsync(fd)
        return sequence, sha256(body)
    finally:
        os.close(fd)


def _tombstone(old):
    key = idempotency_key(site=config.site(), purpose='library-admin', event_type='tombstone', identity=old.resource.resource_id, revision=old.resource.resource_version)
    if frappe.db.exists(storage.OUTBOX, key):
        return
    tombstone = Tombstone(resource_id=old.resource.resource_id, resource_version=old.resource.resource_version,
        catalog_version=max(storage.now_ms(), old.catalog_version + 1), generation=old.generation + 1,
        reason='revoked', occurred_at_ms=storage.now_ms())
    seq, digest = _journal(tombstone)
    name = storage.identity('tombstone', key)
    storage.insert(storage.TOMBSTONE, name, site=config.site(), tombstone_id=name, scope_kind='resource',
        scope_id=tombstone.resource_id, resource_version=tombstone.resource_version, catalog_version=tombstone.catalog_version,
        generation=tombstone.generation, reason=tombstone.reason, occurred_at=storage.utc(tombstone.occurred_at_ms),
        state='deleting', journal_sequence=seq, journal_digest=digest)
    _queue(TombstoneEvent(event_id=key, idempotency_key=key, tombstone=tombstone))
    old_key = idempotency_key(site=config.site(), purpose='library-admin', event_type='catalog', identity=old.catalog_id, revision=old.catalog_version)
    if frappe.db.exists(storage.OUTBOX, old_key):
        storage.update(storage.OUTBOX, old_key, {'state': 'retired'})


def reconcile():
    """Bounded approved pilot catalog; versions include placement+semester changes."""
    current = {}
    deadline = time.monotonic() + 6
    created = 0
    probes = 0
    with policy.gate():
        courses = frappe.conf.get('assistant_pilot_courses', [])
        if not isinstance(courses, list) or len(courses) > 8:
            policy.deny()
        for course in courses:
            # An indexing principal/storage error aborts reconciliation. Only a
            # positively read deleted/unpublished source becomes an empty set.
            for resource, file_name, lesson in policy.resources(None, course):
                current[resource.resource_id] = resource, file_name, lesson
        existing = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'catalog', 'state': ['in', ['pending', 'accepted', 'complete']]}, fields=['name', 'payload_json'], limit_page_length=801)
        if len(existing) > 800:
            policy.deny()
        for row in existing:
            old = CatalogEvent.model_validate_json(row['payload_json']).catalog
            if old.resource.resource_id not in current or current[old.resource.resource_id][0] != old.resource:
                _tombstone(old)
    storage.release_connection()
    complete = True
    for resource, file_name, lesson in current.values():
        if time.monotonic() >= deadline or created >= 2:
            complete = False
            break
        # release_connection() closed the prior session. Reconnected Frappe
        # sessions otherwise revert to MariaDB's default snapshot isolation.
        storage.begin_fresh()
        # Any tombstoned resource stays closed until a separately versioned
        # replacement ID/catalog is commissioned. No late writer revival.
        if frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': resource.resource_id}):
            continue
        identity = sha256(canonical_json(resource.model_dump(mode='json')))
        key = idempotency_key(site=config.site(), purpose='library-admin', event_type='catalog', identity=identity, revision=resource.resource_version)
        if frappe.db.exists(storage.OUTBOX, key):
            continue
        with policy.gate():
            if not any(item[0] == resource and item[1] == file_name
                       for course in courses for item in policy.resources(None, course)):
                policy.deny()
            row, _, _ = lms_read._readable_lesson(lesson)
            attachments = lms_read._lesson_attachments(row, only=file_name)
        storage.release_connection()
        if len(attachments) != 1 or attachments[0][0]['content_type'] != 'application/pdf':
            continue
        meta, path = attachments[0]
        if meta['size'] > 26_214_400:
            continue
        # Hash the authorized source first so refusals bind exact bytes/version.
        with open(path, 'rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        storage.begin_fresh()
        with policy.gate():
            _current_resource(resource, file_name, courses)
            probe = _checked_probe(storage.row(storage.OUTBOX, _probe_key(resource, digest), lock=True), resource, digest, meta['size'])
        storage.release_connection()
        previous_attempts = probe['attempt_count'] if probe else 0
        if probe and probe['state'] == 'probe_refused':
            continue
        if probe and probe['state'] == 'probe_retry' and storage.milliseconds(probe['next_attempt_at']) > storage.now_ms():
            complete = False
            continue
        if probe and probe['state'] == 'probe_validated':
            pages = json.loads(probe['payload_json'])['page_count']
        else:
            if probes >= 2 or time.monotonic() >= deadline:
                complete = False
                break
            probes += 1
            refusal = None
            with open(path, 'rb') as source:
                try:
                    pages = _page_count(source)
                except PdfProbeRefusal as error:
                    refusal = error
                # Bind BOTH success and refusal to the exact descriptor parsed.
                source.seek(0)
                if hashlib.file_digest(source, 'sha256').hexdigest() != digest:
                    policy.deny()
            if refusal is not None:
                _save_probe(resource, file_name, courses, digest, meta['size'], previous_attempts, refusal=refusal)
                if refusal.code == 'pdf_timeout' and previous_attempts < 2:
                    complete = False
                continue
            _save_probe(resource, file_name, courses, digest, meta['size'], previous_attempts, pages=pages)
        catalog = CatalogVersion(catalog_id=identity, catalog_version=resource.resource_version, resource=resource,
            source_digest=digest, byte_length=meta['size'], page_count=pages, upload_id=identity,
            part_count=(meta['size'] + 1_048_575) // 1_048_576, generation=resource.resource_version)
        storage.begin_fresh()
        with policy.gate():
            if not any(item[0] == resource and item[1] == file_name
                       for course in courses for item in policy.resources(None, course)):
                policy.deny()
            _queue(CatalogEvent(event_id=key, idempotency_key=key, catalog=catalog), file_name)
        storage.release_connection()
        created += 1
    return complete

def _ack(event):
    response = transport.exchange(purpose='library-admin', events=[event])
    if response.events or len(response.acks) != 1 or response.acks[0].outcome == 'refused':
        raise ValueError('unavailable')


def _upload(row, event, stream, leader, deadline):
    catalog = event.catalog
    # Fresh full source and tuple check before every file part. Files are never
    # looked up from an API-provided URL or filename.
    part_no = row['attempt_count']
    while part_no < catalog.part_count and time.monotonic() < deadline:
        with policy.gate():
            candidates = [item for course in frappe.conf.get('assistant_pilot_courses', []) for item in policy.resources(None, course)
                          if item[0] == catalog.resource and item[1] == row['source_id']]
            if len(candidates) != 1 or frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': catalog.resource.resource_id}):
                policy.deny()
            native, _, _ = lms_read._readable_lesson(candidates[0][2])
            attachments = lms_read._lesson_attachments(native, only=row['source_id'])
            if len(attachments) != 1:
                policy.deny()
            with open(attachments[0][1], 'rb') as source:
                if hashlib.file_digest(source, 'sha256').hexdigest() != catalog.source_digest:
                    policy.deny()
                source.seek(part_no * 1_048_576)
                content = source.read(1_048_576)
        part = FilePart(site=config.site(), upload_id=catalog.upload_id, part_no=part_no,
            catalog_version=catalog.catalog_version, generation=catalog.generation, byte_length=len(content), digest=sha256(content))
        transport.put_part(part, content)
        control._check_fence(stream, leader)
        part_no += 1
        storage.update(storage.OUTBOX, row['name'], {'attempt_count': part_no})
        frappe.db.commit()
    if part_no == catalog.part_count:
        key = idempotency_key(site=config.site(), purpose='library-admin', event_type='upload-complete', identity=catalog.upload_id, revision=catalog.catalog_version)
        complete = CompleteEvent(event_id=key, idempotency_key=key, upload=UploadComplete(upload_id=catalog.upload_id,
            catalog_id=catalog.catalog_id, catalog_version=catalog.catalog_version, source_digest=catalog.source_digest, generation=catalog.generation))
        _ack(complete)
        control._check_fence(stream, leader)
        storage.update(storage.OUTBOX, row['name'], {'state': 'complete'})
        frappe.db.commit()


def pump():
    if not config.files_enabled():
        return
    config.queue(files=True)
    storage.begin_fresh()
    leader = secrets.token_hex(16)
    stream = control._stream(None, None, 'library-admin', leader)
    if stream is None:
        frappe.db.rollback()
        return
    try:
        notices = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'event_type': 'library-notice', 'state': 'pending'},
                                fields=['name'], limit_page_length=100)
        reconciled = reconcile()
        storage.begin_fresh()
        if reconciled:
            for notice in notices:
                storage.update(storage.OUTBOX, notice['name'], {'state': 'complete'})
        # Lease is 35s; files invocation ends before it even with one HTTP wait.
        deadline = time.monotonic() + 12
        rows = frappe.get_all(storage.OUTBOX, filters={'site': config.site(), 'purpose': 'library-admin', 'event_type': ['in', ['catalog', 'tombstone']],
            'state': ['in', ['pending', 'accepted']]}, fields=['name'], order_by='creation asc', limit_page_length=25)
        for item in rows:
            if time.monotonic() >= deadline:
                break
            row = storage.row(storage.OUTBOX, item['name'], lock=True)
            event = CatalogEvent.model_validate_json(row['payload_json']) if row['event_type'] == 'catalog' else TombstoneEvent.model_validate_json(row['payload_json'])
            if row['state'] == 'pending':
                _ack(event)
                control._check_fence(stream, leader)
                storage.update(storage.OUTBOX, row['name'], {'state': 'accepted' if event.type == 'catalog' else 'complete'})
                frappe.db.commit()
            if event.type == 'catalog':
                _upload(row, event, stream, leader, deadline)
        control._check_fence(stream, leader)
        storage.update(storage.INBOX, stream[0], {'leadership_owner': None, 'leadership_until': None})
        frappe.db.commit()
    except Exception:  # noqa: BLE001 - retain offsets and lease for watchdog, no body logging
        frappe.db.rollback()
    storage.release_connection()
