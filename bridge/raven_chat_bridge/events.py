"""Tiny transactional producers; Redis is touched only after native commit."""
import hashlib

import frappe

from . import config, provisioning, storage
from .v2_rules import canonical_json, idempotency_key


def enqueue_control():
    """After-commit callback, deliberately outside the document transaction.

    Frappe's enqueue(enqueue_after_commit=True) still checks Redis dedup/queue
    size before registering its callback. Register here first to keep hooks tiny.
    A separate bounded wake ID cannot be swallowed by a currently STARTED pump.
    """
    if config.dispatch_enabled():
        # Frappe's check-then-enqueue dedup isn't atomic across web workers.
        # Serialize just this after-commit wake; no native DB lock is held.
        with frappe.cache.lock('assistant-control-wake:' + config.site(), timeout=5, blocking_timeout=1):
            frappe.enqueue('raven_chat_bridge.control.pump', slot=0, event_wake=True, queue=config.queue(), timeout=45,
                job_id='assistant-control:' + config.site() + ':event', deduplicate=True, at_front=True)


def control_created(doc, method=None):  # noqa: ARG001 - native hook signature
    if getattr(doc, 'site', None) == config.site() and getattr(doc, 'purpose', None) in ('jobs', 'chat-metadata'):
        frappe.db.after_commit.add(enqueue_control)


def text(doc):
    value = doc.get('text') if isinstance(doc, dict) else getattr(doc, 'text', '')
    return frappe.utils.strip_html_tags(value or '').replace('\u00a0', ' ').replace('\r\n', '\n').replace('\r', '\n').strip()


def revision(doc):
    value = doc.get('modified') if isinstance(doc, dict) else doc.modified
    # Native modified precision is the durable edit fence, not a client revision.
    return max(1, storage.microseconds(value))


def require_channel(user, channel_id):
    provisioning.require_student_eligibility(user)
    config.allowed_principal(user)
    bot = provisioning.service_bot()
    student = frappe.db.get_value('Raven User', {'user': user, 'type': 'User', 'enabled': 1}, 'name')
    channel = frappe.get_doc('Raven Channel', channel_id)
    if not student or not getattr(channel, 'is_direct_message', False) or getattr(channel, 'is_thread', False) or {getattr(channel, 'dm_user_1', None), getattr(channel, 'dm_user_2', None)} != {student, bot.raven_user}:
        raise frappe.PermissionError('Assistant is not authorized')
    if not frappe.db.exists('Raven Channel Member', {'channel_id': channel_id, 'user_id': student}):
        raise frappe.PermissionError('Assistant is not authorized')
    return bot


def _hook(doc, edited=False):
    try:
        enabled = config.dispatch_enabled()
    except frappe.ValidationError:
        return
    if not enabled or getattr(doc, 'is_bot_message', False) or getattr(doc, 'message_type', None) != 'Text':
        return
    owner = getattr(doc, 'owner', None)
    if owner != frappe.session.user:
        return
    # Read-only DM classification. Ordinary Raven saves never become assistant work.
    bot = frappe.conf.get('assistant_service_bot')
    bot_user = frappe.db.get_value('Raven Bot', bot, 'raven_user') if bot else None
    if not bot_user:
        return
    channel = frappe.get_doc('Raven Channel', doc.channel_id)
    if bot_user not in (getattr(channel, 'dm_user_1', None), getattr(channel, 'dm_user_2', None)):
        return
    require_channel(owner, doc.channel_id)
    if edited:
        before = doc.get_doc_before_save()
        if before and text(before) == text(doc):
            return
    digest = hashlib.sha256(text(doc).encode()).hexdigest()
    rev = revision(doc)
    key = idempotency_key(site=config.site(), purpose='jobs', event_type='submit', identity=doc.name, revision=rev)
    payload = {'source_id': doc.name, 'source_revision': rev, 'channel_id': doc.channel_id, 'payload_digest': digest}
    row = {'site': config.site(), 'event_id': key, 'purpose': 'jobs', 'event_type': 'submit', 'idempotency_key': key,
           'native_owner': owner, 'channel_id': doc.channel_id, 'source_id': doc.name, 'source_revision': rev,
           'job_id': storage.reference_id(config.site(), doc.name, rev), 'payload_digest': digest,
           'payload_json': canonical_json(payload).decode(), 'state': 'pending', 'attempt_count': 0,
           'next_attempt_at': storage.utc(storage.now_ms()), 'fence': 0}
    # Bound complete bridge row, including native owner, fields and JSON overhead.
    if storage.hook_row_size(row) > 2048:
        raise frappe.ValidationError('Assistant outbox size limit')
    if not frappe.db.exists(storage.OUTBOX, key):
        storage.insert(storage.OUTBOX, key, **row)


def enqueue_student_message(doc, method=None):  # noqa: ARG001 - native hook signature
    _hook(doc)


def enqueue_edited_student_message(doc, method=None):  # noqa: ARG001 - native hook signature
    _hook(doc, edited=True)
