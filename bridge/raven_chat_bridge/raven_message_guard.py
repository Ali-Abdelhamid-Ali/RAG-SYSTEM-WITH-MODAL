"""Narrow privacy guard for Raven's existing-batch composer retry route.

Unmanaged Raven sends retain their native implementation. Managed assistant
batches are checked using metadata before native Raven can load their bodies.
The guard remains active when chat dispatch is disabled.
"""
from __future__ import annotations

import frappe

from . import pilot_scope
from .events import _student_and_bot, _is_owned_parent_dm, _has_current_channel_access
from .lms_compatibility import native_compose_supports_selection


def _deny():
    raise frappe.PermissionError("Raven assistant batch is not authorized")


def _strict_managed_channel(channel_id):
    """Only a positively read ordinary channel/bot can be treated as unmanaged."""
    try:
        channel = frappe.get_doc("Raven Channel", channel_id)
        if getattr(channel, "name", None) != channel_id:
            _deny()
        thread_bot = getattr(channel, "thread_bot", None)
        if thread_bot is not None and not isinstance(thread_bot, str):
            _deny()
        if getattr(channel, "is_ai_thread", False) and not thread_bot:
            _deny()
        bot_names = [thread_bot] if isinstance(thread_bot, str) and thread_bot else []
        if getattr(channel, "is_direct_message", False):
            for identity in (getattr(channel, "dm_user_1", None), getattr(channel, "dm_user_2", None)):
                if not isinstance(identity, str) or not identity:
                    _deny()
                name = frappe.db.get_value("Raven Bot", {"raven_user": identity}, "name")
                if name is not None and (not isinstance(name, str) or not name):
                    _deny()
                if name:
                    bot_names.append(name)
        for name in bot_names:
            bot = frappe.get_doc("Raven Bot", name)
            if getattr(bot, "name", None) != name:
                _deny()
            owner = getattr(bot, "student_user", None)
            if owner is not None and not isinstance(owner, str):
                _deny()
            if isinstance(owner, str) and owner:
                return bot
        return None
    except Exception:
        _deny()


def _owned_channel(user, channel_id):
    pilot_scope.require_channel(user, channel_id)
    pair = _student_and_bot(user)
    if pair is None:
        _deny()
    raven_user, bot = pair
    channel = frappe.get_doc("Raven Channel", channel_id)
    if not _has_current_channel_access(user, raven_user, channel_id):
        _deny()
    if _is_owned_parent_dm(channel, raven_user, bot):
        return
    if not (getattr(channel, "is_thread", False) and getattr(channel, "is_ai_thread", False) and getattr(channel, "is_dm_thread", False) and getattr(channel, "thread_bot", None) == bot.name):
        _deny()
    root = getattr(channel, "channel_name", None)
    parent_id = frappe.db.get_value("Raven Message", root, "channel_id") if isinstance(root, str) and root else None
    if not isinstance(parent_id, str) or not _has_current_channel_access(user, raven_user, parent_id):
        _deny()
    parent = frappe.get_doc("Raven Channel", parent_id)
    if not _is_owned_parent_dm(parent, raven_user, bot):
        _deny()


def _batch_metadata(client_id):
    if not isinstance(client_id, str) or not client_id:
        return []
    rows = frappe.get_all("Raven Message", filters={"message_batch_id": client_id}, fields=["name", "owner", "channel_id", "message_batch_id"], order_by="creation asc", limit_page_length=0)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        _deny()
    return rows


def _check_rows(rows, *, user, requested_channel, client_id, classified):
    if not rows:
        return False
    managed = [classified(row.get("channel_id")) is not None for row in rows]
    if not any(managed):
        return False
    if not all(managed):
        _deny()
    for row in rows:
        if row.get("owner") != user or row.get("channel_id") != requested_channel or (client_id is not None and row.get("message_batch_id") != client_id):
            _deny()
        _owned_channel(user, row["channel_id"])
    return True


@frappe.whitelist(methods=["POST"])
def send_message_with_attachments(
    channel_id: str,
    content: str | None = None,
    files: list[dict] | str | None = None,
    client_id: str | None = None,
    is_reply: bool = False,
    linked_message: str | None = None,
    send_silently: bool = False,
    link_doctype: str | None = None,
    link_document: str | None = None,
    library_selection_token: str | None = None,
):
    """Delegate native compose after protecting managed batch idempotency results."""
    user = getattr(getattr(frappe, "session", None), "user", None)
    classifications = {}
    def classified(channel):
        if not isinstance(channel, str) or not channel:
            _deny()
        if channel not in classifications:
            classifications[channel] = _strict_managed_channel(channel)
        return classifications[channel]
    before = _batch_metadata(client_id)
    managed = _check_rows(before, user=user, requested_channel=channel_id, client_id=client_id, classified=classified)
    if classified(channel_id) is not None:
        _owned_channel(user, channel_id)
        managed = True
        if before and not _check_rows(before, user=user, requested_channel=channel_id, client_id=client_id, classified=classified):
            _deny()
    # An RPC override changes route resolution, not this native Python callable.
    from raven.api.raven_message import send_message_with_attachments as native_send
    arguments = dict(channel_id=channel_id, content=content, files=files, client_id=client_id, is_reply=is_reply, linked_message=linked_message, send_silently=send_silently, link_doctype=link_doctype, link_document=link_document)
    if library_selection_token is not None:
        if not native_compose_supports_selection(native_send):
            raise frappe.ValidationError('Native Raven composer does not support library selection tokens')
        arguments['library_selection_token'] = library_selection_token
    result = native_send(**arguments)
    # Recheck metadata and returned documents before Frappe serializes anything.
    # This closes a batch appearing/changing between the precheck and delegation.
    classifications.clear()
    after = _batch_metadata(client_id)
    after_managed = _check_rows(after, user=user, requested_channel=channel_id, client_id=client_id, classified=classified)
    if managed and after and not after_managed:
        _deny()
    if isinstance(result, (list, tuple)):
        returned = [{field: (doc.get(field) if isinstance(doc, dict) else getattr(doc, field, None)) for field in ("name", "owner", "channel_id", "message_batch_id")} for doc in result]
        returned_managed = _check_rows(returned, user=user, requested_channel=channel_id, client_id=client_id, classified=classified)
        if managed and not returned_managed:
            _deny()
        if managed:
            _owned_channel(user, channel_id)
    elif managed:
        _deny()
    return result
