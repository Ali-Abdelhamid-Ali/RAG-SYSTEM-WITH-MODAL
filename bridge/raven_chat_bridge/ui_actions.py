"""Bridge-owned Raven message actions, all re-authorized on the server."""

from __future__ import annotations

import frappe

from .events import (
    HANDOFF_CHANNEL_FIELD,
    _authorized_thread_bot,
    _session_owner_for_thread,
    _text,
    approve_memory_fact,
    handoff_status,
    set_message_feedback,
)

ACTION_REMEMBER = "RAG Chat: Remember selected message"
ACTION_FEEDBACK = "RAG Chat: Rate assistant reply"
ACTION_STATUS = "RAG Chat: Check response status"
BRIDGE_ACTION_NAMES = frozenset({ACTION_REMEMBER, ACTION_FEEDBACK, ACTION_STATUS})


def filter_message_actions(message, actions):
    """Hide bridge actions unless the selected message belongs to this student's AI thread.

    Called by the small Raven fork hook while it resolves the native action menu.
    It only filters bridge-owned names and leaves all other Raven actions alone.
    The invoked action methods independently repeat all authorization checks.
    """
    channel_id = _thread_channel_for_message(message)
    user = getattr(frappe.session, "user", None)
    bot = _authorized_thread_bot(user, channel_id) if isinstance(user, str) and isinstance(channel_id, str) else None
    if bot is None:
        return [action for action in actions if _action_name(action) not in BRIDGE_ACTION_NAMES]

    is_student_question = getattr(message, "owner", None) == user and not getattr(message, "is_bot_message", False)
    is_own_bot_reply = bool(
        getattr(message, "is_bot_message", False)
        and getattr(message, "bot", None) == getattr(bot, "raven_user", None)
    )
    allowed_actions = set()
    if is_student_question:
        allowed_actions.update({ACTION_REMEMBER, ACTION_STATUS})
    if is_own_bot_reply:
        allowed_actions.add(ACTION_FEEDBACK)
    return [
        action
        for action in actions
        if _action_name(action) not in BRIDGE_ACTION_NAMES or _action_name(action) in allowed_actions
    ]


@frappe.whitelist(methods=["POST"])
def approve_memory_fact_from_action(source_message_id: str, kind: str = "preference") -> dict:
    """Explicitly save the selected student message as a memory fact."""
    source, channel_id = _authorized_source(source_message_id, require_student_message=True)
    return approve_memory_fact(channel_id, source_message_id, _text(source), kind)


@frappe.whitelist(methods=["POST"])
def set_message_feedback_from_action(
    source_message_id: str, feedback: str | None = None,
    reason_code: str | None = None, detail: str | None = None,
    suggested_answer: str | None = None,
) -> dict:
    """Rate only a selected reply from the authenticated student's managed bot."""
    source, channel_id = _authorized_source(source_message_id, require_student_message=False)
    bot = _authorized_thread_bot(frappe.session.user, channel_id)
    if not getattr(source, "is_bot_message", False) or getattr(source, "bot", None) != getattr(bot, "raven_user", None):
        raise frappe.PermissionError("feedback is only available for this assistant's reply")
    return set_message_feedback(channel_id, source_message_id, feedback,
                                reason_code=reason_code, detail=detail, suggested_answer=suggested_answer)


@frappe.whitelist(methods=["POST"])
def handoff_status_from_action(source_message_id: str) -> dict:
    """Show the selected question's durable state without exposing prompts or errors."""
    _, channel_id = _authorized_source(source_message_id, require_student_message=True)
    status = handoff_status(channel_id, source_message_id).get("status")
    return {"message": _STATUS_MESSAGES.get(status, "Response status is unavailable.")}


_STATUS_MESSAGES = {
    "handoff_pending": "Your question is waiting to be accepted.",
    "queued": "Your question is queued.",
    "dispatching": "Your question is being sent to the assistant.",
    "generating": "The assistant is preparing a reply.",
    "delivering": "The reply is being delivered to this conversation.",
    "delivered": "The reply was delivered.",
    "uncertain": "Delivery is uncertain. Open the assistant panel to review the next step.",
    "stale": "This question changed before delivery.",
    "failed": "This request could not be completed.",
    "cancelled": "This uncertain request was cancelled.",
}


def _authorized_source(source_message_id: str, *, require_student_message: bool):
    if not isinstance(source_message_id, str) or not source_message_id or len(source_message_id) > 255:
        raise frappe.ValidationError("Raven message is invalid")
    source = frappe.get_doc("Raven Message", source_message_id)
    channel_id = _thread_channel_for_message(source)
    if not isinstance(channel_id, str) or not channel_id:
        raise frappe.PermissionError("Raven message is not in a managed assistant thread")
    user = _session_owner_for_thread(channel_id)
    if require_student_message and (getattr(source, "owner", None) != user or getattr(source, "is_bot_message", False)):
        raise frappe.PermissionError("Raven message is not this student's question")
    return source, channel_id


def _thread_channel_for_message(message) -> str | None:
    marked = getattr(message, HANDOFF_CHANNEL_FIELD, None)
    if isinstance(marked, str) and marked:
        return marked
    channel_id = getattr(message, "channel_id", None)
    return channel_id if isinstance(channel_id, str) and channel_id else None


def _action_name(action) -> str | None:
    if isinstance(action, dict):
        return action.get("action_name")
    return getattr(action, "action_name", None)
