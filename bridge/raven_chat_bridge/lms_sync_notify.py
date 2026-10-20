"""Native content changes write durable IDs-only file work inside their TX."""
import frappe

from . import config, storage
from .v2_rules import canonical_json, sha256


def _hook(doc, method=None):
    if config.full_academic_sync_enabled():
        # Exact native dispatch only AFTER Full ON; A0 imports no Full/LMS extension.
        frappe.get_attr('raven_chat_bridge.full_academic_sync.notify')(doc,method)
        return  # Exactly one protocol; Full OFF preserves the unchanged A0 notice path.
    try:
        enabled = config.files_enabled()
    except frappe.ValidationError:
        return
    if not enabled:
        return
    if doc.doctype == 'File' and getattr(doc, 'attached_to_doctype', None) != 'Course Lesson':
        return
    revision = max(1, storage.milliseconds(doc.modified))
    payload = {'doctype': doc.doctype, 'source_id': doc.name, 'revision': revision, 'event': method or 'on_update'}
    key = storage.identity(config.site(), 'library-notice', payload)
    row = {'site': config.site(), 'event_id': key, 'purpose': 'library-admin', 'event_type': 'library-notice',
           'idempotency_key': key, 'source_id': doc.name, 'source_revision': revision,
           'payload_digest': sha256(canonical_json(payload)), 'payload_json': canonical_json(payload).decode(),
           'state': 'pending', 'attempt_count': 0, 'next_attempt_at': storage.utc(storage.now_ms()), 'fence': 0}
    if storage.hook_row_size(row) > 2048:
        raise frappe.ValidationError('Assistant outbox size limit')
    if not frappe.db.exists(storage.OUTBOX, key):
        storage.insert(storage.OUTBOX, key, **row)


def enqueue_lms_content_notice(doc, method=None):
    _hook(doc, method)


def enqueue_lms_file_notice(doc, method=None):
    _hook(doc, method)


def enqueue_lms_reference_notice(doc, method=None):
    _hook(doc, method)
