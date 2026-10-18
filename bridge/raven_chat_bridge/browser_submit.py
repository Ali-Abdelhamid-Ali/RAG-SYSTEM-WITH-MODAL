"""Signed native ports for browser submission. Never a browser-token verifier."""
import frappe
from . import events
from .browser_handoff import browser_dispatch_enabled
from .library_selection import source_library_selection, bind_library_course_after_acceptance
from .provisioning import HANDOFF_CHANNEL_FIELD, HANDOFF_SOURCE_REVISION_FIELD, HANDOFF_STATE_FIELD
from .service_auth import service_purpose

LIMIT = 32

def _authorize(owner, channel, purpose="native-read"):
    # Signature/freshness/replay precede business reads, including mode config.
    events._require_callback_request(purpose=service_purpose(purpose), owner_user_id=owner, channel_id=channel)
    if not browser_dispatch_enabled():
        raise frappe.PermissionError("Browser handoff is disabled")
    bot = events._authorized_thread_bot(owner, channel)
    pair = events._student_and_bot(owner)
    if (bot is None or pair is None or pair[1].name != bot.name
            or not events._has_current_channel_access(owner, pair[0], channel)):
        raise frappe.PermissionError("Assistant channel is unavailable")

def _source(owner, channel, message, revision):
    revision = events._valid_source_revision(revision)
    # Read owner/revision metadata before content, including root-in-parent cases.
    fields = ["owner", HANDOFF_CHANNEL_FIELD, HANDOFF_SOURCE_REVISION_FIELD]
    row = frappe.db.get_value("Raven Message", message, fields, as_dict=True)
    if not row or row.owner != owner or row.get(HANDOFF_CHANNEL_FIELD) != channel or row.get(HANDOFF_SOURCE_REVISION_FIELD) != revision:
        raise frappe.PermissionError("Assistant source is unavailable")
    source = frappe.get_doc("Raven Message", message)
    question = events._text(source)
    if events._authorized_request(channel, owner, message, question) is None or not events._source_revision_is_current(message, question, revision):
        raise frappe.PermissionError("Assistant source is unavailable")
    return source, question, revision

def submit_envelope(*, owner_user_id, channel_id, question_message_id, source_revision):
    _authorize(owner_user_id, channel_id)
    source, question, revision = _source(owner_user_id, channel_id, question_message_id, source_revision)
    selection = source_library_selection(source)
    cleared = selection == {"courses": []}
    return {"schema_version": 1, "owner_user_id": owner_user_id, "channel_id": channel_id,
        "question_message_id": source.name, "source_revision": revision, "question": question,
        "library_selection": None if cleared else selection, "selection_cleared": cleared,
        "image_attachment_id": events._batch_image_attachment_id(source, owner_user_id=owner_user_id)}

def pending_handoffs(*, owner_user_id, channel_id, cursor=None):
    _authorize(owner_user_id, channel_id)
    if cursor is not None and (type(cursor) is not str or not 0 < len(cursor) <= 140 or cursor != cursor.strip() or any(ord(c) < 32 for c in cursor)):
        raise frappe.ValidationError("Invalid pending cursor")
    filters = {"owner": owner_user_id, HANDOFF_CHANNEL_FIELD: channel_id,
        HANDOFF_STATE_FIELD: ("in", ["pending", "retryable"])}
    if cursor is not None:
        filters["name"] = (">", cursor)
    rows = frappe.get_all("Raven Message", filters=filters,
        fields=["name", "owner", HANDOFF_CHANNEL_FIELD, HANDOFF_SOURCE_REVISION_FIELD],
        order_by="name asc", limit_page_length=LIMIT + 1)
    if len(rows) > LIMIT + 1:
        raise frappe.PermissionError("Pending bound exceeded")
    selected = rows[:LIMIT]
    items = []
    for row in selected:
        if row.get("owner") != owner_user_id or row.get(HANDOFF_CHANNEL_FIELD) != channel_id:
            raise frappe.PermissionError("Pending scope mismatch")
        revision = events._valid_source_revision(row.get(HANDOFF_SOURCE_REVISION_FIELD))
        name = row.get("name")
        if type(name) is not str or not name or len(name) > 140:
            raise frappe.PermissionError("Pending source mismatch")
        items.append({"question_message_id": name, "source_revision": revision})
    return {"schema_version": 1, "owner_user_id": owner_user_id, "channel_id": channel_id,
        "items": items, "next_cursor": selected[-1]["name"] if len(rows) > LIMIT else None}

def acknowledge_acceptance(*, owner_user_id, channel_id, question_message_id, source_revision, job_id):
    _authorize(owner_user_id, channel_id, "result-write")
    source, question, revision = _source(owner_user_id, channel_id, question_message_id, source_revision)
    if job_id != events._job_identifier(channel_id, question_message_id, revision):
        raise frappe.ValidationError("Accepted job does not match source")
    # Existing native CAS only moves pending/retryable; delivered is never regressed.
    events._mark_accepted(question_message_id, job_id, source_revision=revision)
    selection = source_library_selection(source)
    if selection is not None and selection != {"courses": []}:
        bind_library_course_after_acceptance(channel_id, selection)
    return {"schema_version": 1, "job_id": job_id}
