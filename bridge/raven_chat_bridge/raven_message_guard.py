"""Session guards around native Raven DM and existing-batch retry boundaries.

Pinned send_batch proof shows native retries load an arbitrary existing batch
before channel ACL checks. A session before_request guard closes that boundary
without adding a whitelisted wrapper or replacing Raven's message controller.
"""
import frappe

from . import config, events, provisioning, storage, personal_native_adapters as personal


def _managed(channel):
    bot_name = frappe.conf.get('assistant_service_bot')
    if not bot_name:
        return False
    if getattr(channel, 'thread_bot', None) == bot_name:
        return True
    bot_user = frappe.db.get_value('Raven Bot', bot_name, 'raven_user')
    return bool(bot_user and bot_user in (getattr(channel, 'dm_user_1', None), getattr(channel, 'dm_user_2', None)))


def validate_private_assistant_channel(doc, method=None):  # noqa: ARG001 - native hook signature
    if _managed(doc):
        if getattr(doc, 'is_thread', False) or not getattr(doc, 'is_direct_message', False) or getattr(doc, 'type', None) != 'Private':
            raise frappe.PermissionError('Assistant DM must be private')
        if frappe.session.user != 'Administrator':
            user = frappe.session.user
            provisioning.require_student_eligibility(user)
            identity = frappe.db.get_value('Raven User', {'user': user, 'type': 'User', 'enabled': 1}, 'name')
            if identity not in (doc.dm_user_1, doc.dm_user_2):
                raise frappe.PermissionError('Assistant is not authorized')
            if frappe.db.exists('Raven Channel', doc.name):
                events.require_channel(user, doc.name)
    before = doc.get_doc_before_save() if hasattr(doc, 'get_doc_before_save') else None
    if before and getattr(doc, 'assistant_course', None) != getattr(before, 'assistant_course', None) and not storage.TRUSTED.get():
        raise frappe.PermissionError('Use assistant selection')


def channel_permission(doc, ptype=None, user=None, **kwargs):  # noqa: ARG001 - native hook signature
    if _managed(doc):
        events.require_channel(user or frappe.session.user, doc.name)
    return True


def member_guard(doc, method=None):  # noqa: ARG001 - native hook signature
    channel = frappe.get_doc('Raven Channel', doc.channel_id)
    if not _managed(channel):
        return
    bot = provisioning.service_bot()
    participants = {channel.dm_user_1, channel.dm_user_2}
    if getattr(doc, 'user_id', None) not in participants or len(participants) != 2 or bot.raven_user not in participants:
        raise frappe.PermissionError('Assistant DM membership is fixed')
    if frappe.session.user != 'Administrator':
        student = frappe.db.get_value('Raven User', {'user': frappe.session.user, 'enabled': 1, 'type': 'User'}, 'name')
        if student not in participants:
            raise frappe.PermissionError('Assistant is not authorized')


def before_request():
    request = getattr(frappe, 'request', None)
    command = getattr(frappe, 'form_dict', {}).get('cmd', '')
    path = getattr(request, 'path', '')
    route = 'raven.api.raven_message.send_message_with_attachments'
    if command != route and path != '/api/method/' + route:
        return
    config.reject_client_claims()
    data = frappe.form_dict
    channel_id = data.get('channel_id')
    user = frappe.session.user
    requested = frappe.get_doc('Raven Channel', channel_id)
    if personal.managed(requested):personal.permission(requested,ptype='read',user=user)
    if _managed(requested):
        events.require_channel(user, channel_id)
    client = data.get('client_id')
    if not client:
        return
    # Native message_batch_id is indexed. Current shared range lock holds the
    # batch stable through native response serialization, including empty gaps.
    rows = frappe.db.sql('SELECT name, owner, channel_id FROM `tabRaven Message` WHERE message_batch_id=%s LOCK IN SHARE MODE', (client,), as_dict=True)
    if len(rows) > 100:
        raise frappe.PermissionError('Assistant batch unavailable')
    for row in rows:
        if row['owner'] != user or row['channel_id'] != channel_id:
            raise frappe.PermissionError('Assistant batch unavailable')
        if _managed(frappe.get_doc('Raven Channel', row['channel_id'])):
            events.require_channel(user, row['channel_id'])


def validate_message(doc, method=None):  # noqa: ARG001 - native hook signature
    """Runs before native controller dispatch, even while bridge dispatch is off."""
    channel = frappe.get_doc('Raven Channel', doc.channel_id)
    if not _managed(channel):
        return
    provisioning.service_bot()  # Refuse is_ai_bot=1 before Raven on_update.
    if storage.TRUSTED.get():
        return
    if getattr(doc, 'is_bot_message', False) or getattr(doc, 'owner', frappe.session.user) != frappe.session.user:
        raise frappe.PermissionError('Assistant source is not authorized')
    events.require_channel(frappe.session.user, doc.channel_id)


def validate_bot(doc, method=None):  # noqa: ARG001 - native hook signature
    if getattr(doc, 'name', None) == frappe.conf.get('assistant_service_bot'):
        if getattr(doc, 'is_ai_bot', False) or getattr(doc, 'bot_functions', None) or getattr(doc, 'student_user', None):
            raise frappe.PermissionError('Assistant service bot must use native DM only')
