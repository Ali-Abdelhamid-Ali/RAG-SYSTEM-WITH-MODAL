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
count = len(PdfReader(sys.stdin.buffer, strict=True).pages)
if not 1 <= count <= 200:
    raise SystemExit(1)
print(count)
"""


def _page_count(stream):
    probe = subprocess.run([sys.executable, '-I', '-c', _PDF_PROBE], stdin=stream, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=3, check=False, close_fds=True, env={'PATH': os.defpath})
    if probe.returncode or not probe.stdout.strip().isdigit() or len(probe.stdout) > 4:
        raise ValueError('size_limit')
    count = int(probe.stdout)
    if not 1 <= count <= 200:
        raise ValueError('size_limit')
    return count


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
    key = idempotency_key(site=config.site(), purpose='library-admin', event_type='tombstone', identity=old.resource.resource_id, revision=old.generation + 1)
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


def _repair_tombstone(row, event):
    """Requeue the legacy version-keyed event without changing its deletion fence.

    A refused backend event is immutable. Give the corrected event its canonical
    identity and retain the original row and native tombstone for audit/retries.
    """
    tombstone = event.tombstone
    key = idempotency_key(site=config.site(), purpose='library-admin', event_type='tombstone',
        identity=tombstone.resource_id, revision=tombstone.generation)
    if event.idempotency_key == key:
        return False
    legacy = idempotency_key(site=config.site(), purpose='library-admin', event_type='tombstone',
        identity=tombstone.resource_id, revision=tombstone.resource_version)
    if (event.idempotency_key != legacy or event.event_id != legacy or row['name'] != legacy
            or not frappe.db.exists(storage.TOMBSTONE, {'site': config.site(), 'scope_id': tombstone.resource_id,
                'resource_version': tombstone.resource_version, 'generation': tombstone.generation,
                'catalog_version': tombstone.catalog_version})):
        policy.deny()
    replacement = TombstoneEvent(event_id=key, idempotency_key=key, tombstone=tombstone)
    existing = storage.row(storage.OUTBOX, key)
    if existing and existing['payload_digest'] != sha256(canonical_json(replacement.model_dump(mode='json'))):
        policy.deny()
    _queue(replacement)
    storage.update(storage.OUTBOX, row['name'], {'state': 'retired', 'last_code': 'idempotency_conflict'})
    return True


def reconcile():
    """Bounded approved pilot catalog; versions include placement+semester changes."""
    current = {}
    deadline = time.monotonic() + 6
    created = 0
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
        # Parse metadata only in isolated files worker; no extraction/OCR.
        with open(path, 'rb') as stream:
            pages = _page_count(stream)
            stream.seek(0)
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if not 1 <= pages <= 200:
            continue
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


def _file_stamp(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _snapshot_part(path, catalog, part_no):
    """Hash the complete version and capture its part in the same bounded pass."""
    size = catalog.byte_length
    start = part_no * 1_048_576
    if not 0 < size <= 26_214_400 or not 0 <= start < size:
        policy.deny()
    digest, content, position = hashlib.sha256(), bytearray(), 0
    with open(path, 'rb') as source:
        before = os.fstat(source.fileno())
        if before.st_size != size:
            policy.deny()
        while position < size:
            chunk = source.read(min(1_048_576, size - position))
            if not chunk:
                break
            digest.update(chunk)
            left, right = max(start, position), min(start + 1_048_576, position + len(chunk))
            if right > left:
                content.extend(chunk[left - position:right - position])
            position += len(chunk)
        after = os.fstat(source.fileno())
    if position != size or _file_stamp(before) != _file_stamp(after) or digest.hexdigest() != catalog.source_digest:
        policy.deny()
    return bytes(content)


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
            content = _snapshot_part(attachments[0][1], catalog, part_no)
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
            'state': ['in', ['pending', 'accepted']], 'next_attempt_at': ['<=', storage.utc(storage.now_ms())]},
            fields=['name'], order_by='next_attempt_at asc, creation asc', limit_page_length=25)
        for item in rows:
            if time.monotonic() >= deadline:
                break
            try:
                control._check_fence(stream, leader)
                row = storage.row(storage.OUTBOX, item['name'], lock=True)
                event = CatalogEvent.model_validate_json(row['payload_json']) if row['event_type'] == 'catalog' else TombstoneEvent.model_validate_json(row['payload_json'])
                if event.type == 'tombstone' and _repair_tombstone(row, event):
                    frappe.db.commit()
                    continue
                if row['state'] == 'pending':
                    _ack(event)
                    control._check_fence(stream, leader)
                    storage.update(storage.OUTBOX, row['name'], {'state': 'accepted' if event.type == 'catalog' else 'complete', 'last_code': None})
                    frappe.db.commit()
                if event.type == 'catalog':
                    _upload(row, event, stream, leader, deadline)
            except Exception:  # noqa: BLE001 - isolate durable retries, never log provider/body/exception text
                storage.begin_fresh()
                control._check_fence(stream, leader)
                storage.update(storage.OUTBOX, item['name'], {'last_code': 'unavailable',
                    'next_attempt_at': storage.utc(storage.now_ms() + 60_000)})
                frappe.db.commit()
        control._check_fence(stream, leader)
        storage.update(storage.INBOX, stream[0], {'leadership_owner': None, 'leadership_until': None})
        frappe.db.commit()
    except Exception:  # noqa: BLE001 - retain offsets and lease for watchdog, no body logging
        frappe.db.rollback()
    storage.release_connection()
