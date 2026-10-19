"""Native durable ledgers; document guards also protect generic REST writes."""
import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

import frappe

TRUSTED = ContextVar('assistant_worker_write', default=False)
OUTBOX = 'Assistant Outbox'
INBOX = 'Assistant Inbox Receipt'
VAULT = 'Assistant Answer Vault'
POLICY = 'Assistant Policy Lock'
TOMBSTONE = 'Assistant Tombstone'


def now_ms():
    return time.time_ns() // 1_000_000


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).replace(tzinfo=None)


def microseconds(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def milliseconds(value):
    return microseconds(value) // 1000


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def reference_id(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'assistant-v2:' + identity(*parts)))


@contextmanager
def trusted():
    token = TRUSTED.set(True)
    try:
        yield
    finally:
        TRUSTED.reset(token)


def insert(doctype, name, **values):
    with trusted():
        return frappe.get_doc(dict(doctype=doctype, name=name, **values)).insert(ignore_permissions=True, set_name=name)


def update(doctype, name, values):
    frappe.db.set_value(doctype, name, values, update_modified=False)


def row(doctype, name, *, lock=False):
    # Explicit primary locking read: ORM/cache reads cannot supply a grant.
    suffix = ' FOR UPDATE' if lock else ''
    rows = frappe.db.sql(f'SELECT * FROM `tab{doctype}` WHERE name=%s{suffix}', (name,), as_dict=True)
    return rows[0] if rows else None


def release_connection():
    """Call only after committing snapshots; never leave an HTTP-spanning DB TX."""
    frappe.db.commit()
    frappe.db.close()


def begin_fresh():
    """Discard prior consistent-read snapshots before a native operation gate.

    Worker and explicit session RPC boundaries call this before any business
    mutation. READ COMMITTED ensures native LMS helpers cannot reuse a snapshot
    created before a native gate. fresh_reads adds native row locks without a
    coverage claim; policy_locks also serializes attested covered mutations.
    """
    frappe.db.rollback()
    frappe.db.sql('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')


def hook_row_size(row):
    """Conservative complete inserted-row JSON, including native field overhead."""
    envelope = dict(doctype=OUTBOX, name=row['event_id'], owner=frappe.session.user,
        modified_by=frappe.session.user, creation='2000-01-01 00:00:00.000000', modified='2000-01-01 00:00:00.000000',
        docstatus=0, idx=0, owner_pseudonym=None, native_owner=None, channel_id=None, source_id=None,
        source_revision=None, job_id=None, lease_owner=None, lease_until=None, last_code=None)
    envelope.update(row)
    return len(json.dumps(envelope, default=str, ensure_ascii=False, separators=(',', ':')).encode())
