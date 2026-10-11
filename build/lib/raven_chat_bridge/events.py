"""A narrowly scoped Frappe-to-RAG bridge for verified student Raven threads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from hashlib import sha256
import hmac
from ipaddress import ip_address, ip_network
import json
from uuid import UUID, uuid5
from urllib.parse import urlsplit

import frappe
import requests

from .provisioning import (
    HANDOFF_ATTEMPTS_FIELD,
    HANDOFF_CHANNEL_FIELD,
    HANDOFF_JOB_ID_FIELD,
    HANDOFF_NEXT_ATTEMPT_FIELD,
    HANDOFF_QUESTION_DIGEST_FIELD,
    HANDOFF_STATE_FIELD,
    STUDENT_USER_FIELD,
    _assert_student_bot,
    has_configured_student_role,
    require_message_handoff_custom_fields,
)


# This is the same durable, non-secret identifier used by the API persistence
# adapter.  Keeping the source-message-derived IDs identical on both trusted
# servers lets the bridge reject a callback for a different Raven message.
_RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")
_MAX_HANDOFF_ATTEMPTS = 5
_RECONCILE_BATCH_SIZE = 25


def enqueue_student_message(doc, method=None) -> None:
    """Enqueue a human message only after validating its student-owned AI thread."""
    if not _feature_enabled():
        return
    channel_id = getattr(doc, "channel_id", None)
    user = getattr(doc, "owner", None)
    if not isinstance(channel_id, str) or not isinstance(user, str) or getattr(doc, "is_bot_message", False):
        return
    bot = _authorized_thread_bot(user, channel_id)
    question = _text(doc)
    if bot is None or not question:
        return
    enqueue_verified_handoff(channel_id=channel_id, user=user, question_id=doc.name, question=question, source=doc)


def enqueue_verified_handoff(*, channel_id: str, user: str, question_id: str, question: str, source=None) -> None:
    """Record native-source recovery state, then enqueue short API acceptance."""
    _mark_handoff_pending(question_id, question, channel_id=channel_id, source=source)
    frappe.enqueue(
        "raven_chat_bridge.events.call_chat_service", queue=_queue_name(), enqueue_after_commit=True,
        job_name=f"raven-chat:{channel_id}:{question_id}", channel_id=channel_id, user=user,
        question_id=question_id, question=question, timeout=_handoff_job_timeout(),
    )


def call_chat_service(*, channel_id: str, user: str, question_id: str, question: str) -> None:
    """Submit one verified Raven message for durable asynchronous processing.

    This Frappe worker waits only for the API's durable 202 acceptance.  It
    never waits for MedMo, and a later delivery callback is the only path that
    writes the assistant's native Raven message.
    """
    if not _source_digest_is_current(question_id):
        _set_handoff_state(question_id, "stale_source")
        return
    bot = _authorized_request(channel_id, user, question_id, question)
    if bot is None:
        _set_handoff_state(question_id, "failed")
        return
    if not _source_digest_matches(question_id, question):
        _set_handoff_state(question_id, "stale_source")
        return
    attempts = _increment_handoff_attempts(question_id)
    try:
        response = requests.post(
            f"{_service_url()}/v1/raven/jobs", headers={"Authorization": f"Bearer {_service_token()}"},
            json={"owner_user_id": user, "channel_id": channel_id, "question_message_id": question_id, "question": question},
            timeout=(10, _acceptance_timeout()),
        )
    except requests.RequestException as exc:
        _mark_retryable(question_id, attempts)
        return
    if response.status_code != 202:
        _mark_acceptance_status(question_id, attempts, response.status_code)
        return
    try:
        payload = response.json()
    except ValueError as exc:
        _mark_retryable(question_id, attempts)
        return
    try:
        job_id = _assert_job_receipt(payload, channel_id=channel_id, question_id=question_id)
    except frappe.ValidationError:
        _mark_retryable(question_id, attempts)
        return
    _mark_accepted(question_id, job_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def deliver_job_result(
    *,
    job_id: str,
    owner_user_id: str,
    channel_id: str,
    question_message_id: str,
    reply_message_id: str,
    reply: str,
    question_digest: str,
) -> dict[str, str]:
    """Accept an API-only result callback and insert its Raven reply once.

    This endpoint is deliberately unauthenticated at the Frappe session layer
    so the private API can call it, but it requires its distinct callback token
    with a constant-time comparison.  Browser clients never receive that token.
    A callback failure is a delivery failure for the API to retry; it cannot
    cause another model request.
    """
    _require_callback_request()
    _required_callback_text(job_id, "job_id")
    _required_callback_text(owner_user_id, "owner_user_id")
    _required_callback_text(channel_id, "channel_id")
    _required_callback_text(question_message_id, "question_message_id")
    _required_callback_text(reply_message_id, "reply_message_id")
    if not isinstance(reply, str) or not reply.strip() or len(reply.encode("utf-8")) > 65535:
        raise frappe.ValidationError("Raven callback reply is required")

    if job_id != _stable_identifier("raven-job-v1", channel_id, question_message_id):
        raise frappe.ValidationError("Raven callback job ID does not match its source")
    if reply_message_id != _stable_identifier("raven-reply-v1", channel_id, question_message_id):
        raise frappe.ValidationError("Raven callback reply ID does not match its source")

    source = _callback_source_or_404(question_message_id)
    question = _text(source)
    if question_digest != _question_digest(question):
        _raise_stale_source()
    bot = _authorized_request(channel_id, owner_user_id, question_message_id, question)
    if bot is None:
        _raise_callback_status(403, "forbidden")
    _send_once_as_student_bot(
        channel_id=channel_id,
        bot=bot,
        reply_id=reply_message_id,
        reply=_safe_raven_html(reply),
    )
    _set_handoff_state(question_message_id, "delivered", job_id=job_id)
    return {"job_id": job_id, "status": "delivered"}


@frappe.whitelist(methods=["POST"])
def get_chat_history(channel_id: str, before: str | None = None, limit: int = 30) -> dict:
    """Return one owner-authorized page from the chat service's opaque cursor API."""
    user = _session_owner_for_thread(channel_id)
    try:
        page_size = int(limit)
    except (TypeError, ValueError):
        raise frappe.ValidationError("history limit must be an integer") from None
    if not 1 <= page_size <= 100:
        raise frappe.ValidationError("history limit must be 1..100")
    if before is not None and (
        not isinstance(before, str)
        or not before
        or len(before) > 2048
        or not before.isascii()
    ):
        raise frappe.ValidationError("history cursor is invalid")
    payload = {"owner_user_id": user, "channel_id": channel_id, "limit": page_size}
    if before is not None:
        payload["before"] = before
    return _service_json("post", "/v1/raven/history", payload)


@frappe.whitelist(methods=["POST"])
def rename_chat(channel_id: str, title: str) -> dict:
    """Store an owner-selected title without changing Raven's root-message key."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(title, str):
        raise frappe.ValidationError("chat title is invalid")
    title = title.strip()
    if not title or len(title) > 255 or len(title.encode("utf-8")) > 255:
        raise frappe.ValidationError("chat title is invalid")
    return _service_json(
        "patch", "/v1/raven/chats/title", {"owner_user_id": user, "channel_id": channel_id, "title": title}
    )


@frappe.whitelist(methods=["POST"])
def set_message_feedback(channel_id: str, message_id: str, feedback: str | None = None) -> dict:
    """Set one simple owner-authorized assistant-message rating."""
    user = _session_owner_for_thread(channel_id)
    _require_uuid(message_id, "message ID")
    if feedback not in {"like", "dislike", None}:
        raise frappe.ValidationError("feedback must be like, dislike, or empty")
    return _service_json(
        "post",
        "/v1/raven/messages/feedback",
        {"owner_user_id": user, "channel_id": channel_id, "message_id": message_id, "feedback": feedback},
    )


@frappe.whitelist(methods=["POST"])
def approve_memory_fact(channel_id: str, source_message_id: str, fact: str, kind: str = "preference") -> dict:
    """Forward a student's explicit fact approval after source/thread verification."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(fact, str) or not fact.strip() or len(fact) > 2048 or len(fact.encode("utf-8")) > 2048:
        raise frappe.ValidationError("memory fact is invalid")
    if kind not in {"preference", "profile"}:
        raise frappe.ValidationError("memory kind is invalid")
    if not isinstance(source_message_id, str) or not source_message_id or len(source_message_id) > 255:
        raise frappe.ValidationError("memory source is invalid")
    source = frappe.get_doc("Raven Message", source_message_id)
    if not _verify_question(channel_id, user, source_message_id, _text(source)):
        raise frappe.PermissionError("memory source is not in this student thread")
    return _service_json(
        "post",
        "/v1/raven/memory/facts",
        {
            "owner_user_id": user,
            "approved_by_user_id": user,
            "channel_id": channel_id,
            "source_message_id": source_message_id,
            "fact": fact.strip(),
            "kind": kind.strip(),
        },
    )


@frappe.whitelist(methods=["POST"])
def forget_memory_fact(channel_id: str, fact_id: str) -> dict:
    """Forward explicit forgetting only from an authenticated owner's AI thread."""
    user = _session_owner_for_thread(channel_id)
    _require_uuid(fact_id, "memory fact ID")
    return _service_json("delete", "/v1/raven/memory/facts", {"owner_user_id": user, "fact_id": fact_id})


@frappe.whitelist(methods=["POST"])
def handoff_status(channel_id: str, question_message_id: str) -> dict[str, str | int | None]:
    """Expose only safe native handoff state to the authenticated thread owner."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(question_message_id, str) or not question_message_id or len(question_message_id) > 255:
        raise frappe.ValidationError("handoff source is invalid")
    source = frappe.get_doc("Raven Message", question_message_id)
    if not _verify_question(channel_id, user, question_message_id, _text(source)):
        raise frappe.PermissionError("handoff source is not in this student thread")
    local_state = getattr(source, HANDOFF_STATE_FIELD, None)
    job_id = getattr(source, HANDOFF_JOB_ID_FIELD, None)
    if local_state in {"delivered", "failed", "stale_source"} or not isinstance(job_id, str) or not job_id:
        return {"status": local_state or "handoff_pending", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    try:
        status = _service_json(
            "post",
            "/v1/raven/jobs/status",
            {"owner_user_id": user, "channel_id": channel_id, "question_message_id": question_message_id},
        )
    except frappe.ValidationError:
        # Do not present local acceptance as completion when the ledger cannot
        # be read.  The student can see that delivery is still uncertain.
        return {"status": "unavailable", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    if status.get("job_id") != job_id or not isinstance(status.get("status"), str):
        return {"status": "unavailable", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    return {"status": status["status"], "job_id": job_id, "updated_at": status.get("updated_at")}


@frappe.whitelist(methods=["POST"])
def get_assistant_panel(channel_id: str) -> dict:
    """Load bounded native assistant metadata once when its thread panel opens."""
    try:
        user = _session_owner_for_thread(channel_id)
    except frappe.PermissionError:
        # The Raven shell calls this once per opened thread.  Do not expose a
        # bridge control in human/unowned threads or leak why they are ineligible.
        return {"managed": False}
    header = _service_json("post", "/v1/raven/chats/header", {"owner_user_id": user, "channel_id": channel_id})
    facts = _service_json("post", "/v1/raven/memory/facts/list", {"owner_user_id": user, "limit": 100})
    require_message_handoff_custom_fields()
    pending = frappe.get_all(
        "Raven Message",
        filters={HANDOFF_CHANNEL_FIELD: channel_id, HANDOFF_STATE_FIELD: ["in", ["pending", "retryable", "accepted"]]},
        fields=["name", "text", "creation", HANDOFF_STATE_FIELD, HANDOFF_JOB_ID_FIELD, HANDOFF_ATTEMPTS_FIELD],
        order_by="creation desc",
        limit_page_length=10,
    )
    handoffs = []
    for pending_message in pending:
        preview = _text(pending_message).strip().replace("\n", " ")
        if len(preview) > 160:
            preview = f"{preview[:159].rstrip()}…"
        handoffs.append(
            {
                "name": pending_message.get("name"),
                "question_preview": preview,
                "created_at": _rfc3339_utc(pending_message.get("creation")),
                HANDOFF_STATE_FIELD: pending_message.get(HANDOFF_STATE_FIELD),
                HANDOFF_JOB_ID_FIELD: pending_message.get(HANDOFF_JOB_ID_FIELD),
                HANDOFF_ATTEMPTS_FIELD: pending_message.get(HANDOFF_ATTEMPTS_FIELD),
            }
        )
    return {"managed": True, "chat": header, "facts": facts.get("facts", []), "handoffs": handoffs}


def _rfc3339_utc(value) -> str | None:
    """Return only an explicit UTC timestamp for the native browser client."""
    if not isinstance(value, datetime):
        return None
    normalized = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return normalized.isoformat(timespec="seconds").replace("+00:00", "Z")


@frappe.whitelist(methods=["POST"])
def cancel_uncertain_handoff(channel_id: str, question_message_id: str) -> dict:
    """Acknowledge only an uncertain durable job; never regenerate its source."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(question_message_id, str) or not question_message_id or len(question_message_id) > 255:
        raise frappe.ValidationError("handoff source is invalid")
    source = frappe.get_doc("Raven Message", question_message_id)
    if not _verify_question(channel_id, user, question_message_id, _text(source)):
        raise frappe.PermissionError("handoff source is not in this student thread")
    status = handoff_status(channel_id, question_message_id)
    if status.get("status") != "uncertain":
        raise frappe.ValidationError("only an uncertain response can be cancelled")
    return _service_json(
        "post",
        "/v1/raven/jobs/cancel-uncertain",
        {"owner_user_id": user, "channel_id": channel_id, "question_message_id": question_message_id},
    )


def reconcile_pending_handoffs() -> None:
    """Requeue a bounded set of native messages that never reached API acceptance.

    Only bridge-marked pending messages are considered.  The normal ownership
    and source checks run again before each enqueue, so this does not inspect
    or route ordinary human Raven conversations.
    """
    require_message_handoff_custom_fields()
    fields = ["name", "owner", "text", HANDOFF_CHANNEL_FIELD]
    candidates = frappe.get_all(
        "Raven Message",
        filters={HANDOFF_STATE_FIELD: "pending"},
        fields=fields,
        order_by="creation asc",
        limit_page_length=_RECONCILE_BATCH_SIZE,
    )
    candidates += frappe.get_all(
        "Raven Message",
        filters={
            HANDOFF_STATE_FIELD: "retryable",
            HANDOFF_NEXT_ATTEMPT_FIELD: ["<=", frappe.utils.now_datetime()],
        },
        fields=fields,
        order_by=f"{HANDOFF_NEXT_ATTEMPT_FIELD} asc, creation asc",
        limit_page_length=_RECONCILE_BATCH_SIZE,
    )
    for candidate in candidates:
        name = candidate.get("name")
        channel_id = candidate.get(HANDOFF_CHANNEL_FIELD)
        user = candidate.get("owner")
        question = _text(candidate)
        if not isinstance(name, str) or not name:
            continue
        if not all(isinstance(value, str) and value for value in (channel_id, user)) or not question:
            _set_handoff_state(name, "failed")
            continue
        if _authorized_request(channel_id, user, name, question) is None:
            _set_handoff_state(name, "failed")
            continue
        if not _source_digest_matches(name, question):
            _set_handoff_state(name, "stale_source")
            continue
        frappe.enqueue(
            "raven_chat_bridge.events.call_chat_service",
            queue=_queue_name(),
            job_name=f"raven-chat:{channel_id}:{name}",
            channel_id=channel_id,
            user=user,
            question_id=name,
            question=question,
            timeout=_handoff_job_timeout(),
        )


def initial_dm_bot(message):
    """Return the student's bot only for its verified, non-bot parent DM message."""
    user = getattr(message, "owner", None)
    channel_id = getattr(message, "channel_id", None)
    if (
        not isinstance(user, str) or not isinstance(channel_id, str)
        or getattr(message, "is_bot_message", False) or not _text(message)
    ):
        return None
    pair = _student_and_bot(user)
    if pair is None or not frappe.has_permission("Raven Channel", "read", channel_id, user=user):
        return None
    student_raven_user, bot = pair
    channel = frappe.get_doc("Raven Channel", channel_id)
    return bot if _is_owned_parent_dm(channel, student_raven_user, bot) else None


def _authorized_request(channel_id: str, user: str, question_id: str, question: str):
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None or not _verify_question(channel_id, user, question_id, question):
        return None
    return bot


def _authorized_thread_bot(user: str, channel_id: str):
    """Accept only an AI thread rooted in this student's own parent DM."""
    if not _feature_enabled() or not frappe.has_permission("Raven Channel", "read", channel_id, user=user):
        return None
    pair = _student_and_bot(user)
    if pair is None:
        return None
    student_raven_user, bot = pair
    channel = frappe.get_doc("Raven Channel", channel_id)
    if not (
        getattr(channel, "is_thread", False) and getattr(channel, "is_ai_thread", False)
        and getattr(channel, "is_dm_thread", False) and getattr(channel, "thread_bot", None) == bot.name
    ):
        return None
    root_message_id = getattr(channel, "channel_name", None)
    if not isinstance(root_message_id, str) or not root_message_id:
        return None
    parent_id = frappe.db.get_value("Raven Message", root_message_id, "channel_id")
    if not isinstance(parent_id, str) or not parent_id or not frappe.has_permission("Raven Channel", "read", parent_id, user=user):
        return None
    parent = frappe.get_doc("Raven Channel", parent_id)
    return bot if _is_owned_parent_dm(parent, student_raven_user, bot) else None


def _managed_bot_for_channel(channel_id: str):
    """Resolve a bridge-managed bot without trusting the message sender."""
    try:
        channel = frappe.get_doc("Raven Channel", channel_id)
    except Exception:
        return None
    bot_name = getattr(channel, "thread_bot", None)
    if isinstance(bot_name, str) and bot_name:
        bot = _managed_bot(bot_name)
        if bot is not None:
            return bot
    if not getattr(channel, "is_direct_message", False):
        return None
    for raven_user in (getattr(channel, "dm_user_1", None), getattr(channel, "dm_user_2", None)):
        if not isinstance(raven_user, str) or not raven_user:
            continue
        bot_name = frappe.db.get_value("Raven Bot", {"raven_user": raven_user}, "name")
        if isinstance(bot_name, str) and bot_name:
            bot = _managed_bot(bot_name)
            if bot is not None:
                return bot
    return None


def _managed_bot(bot_name: str):
    try:
        bot = frappe.get_doc("Raven Bot", bot_name)
    except Exception:
        return None
    owner = getattr(bot, STUDENT_USER_FIELD, None)
    return bot if isinstance(owner, str) and owner else None


def _student_and_bot(user: str):
    """Resolve one enabled student Raven user and the canonical bot mapping."""
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        return None
    if not has_configured_student_role(user):
        return None
    if frappe.db.get_value("User", user, "enabled") != 1:
        return None
    student_raven_user = frappe.db.get_value("Raven User", {"user": user, "type": "User", "enabled": 1}, "name")
    if not isinstance(student_raven_user, str) or not student_raven_user:
        return None
    bot_name = frappe.db.get_value("Raven Bot", {STUDENT_USER_FIELD: user}, "name")
    if not isinstance(bot_name, str) or not bot_name:
        return None
    bot = frappe.get_doc("Raven Bot", bot_name)
    try:
        _assert_student_bot(bot, user)
    except (frappe.PermissionError, frappe.ValidationError):
        return None
    return student_raven_user, bot


def _is_owned_parent_dm(channel, student_raven_user: str, bot) -> bool:
    return bool(
        getattr(channel, "is_direct_message", False) and not getattr(channel, "is_thread", False)
        and {getattr(channel, "dm_user_1", None), getattr(channel, "dm_user_2", None)} == {student_raven_user, bot.raven_user}
    )


def _verify_question(channel_id: str, user: str, question_id: str, question: str) -> bool:
    source = frappe.get_doc("Raven Message", question_id)
    channel = frappe.get_doc("Raven Channel", channel_id)
    source_matches_thread_root = bool(getattr(channel, "is_thread", False) and getattr(channel, "channel_name", None) == source.name)
    return bool(
        (getattr(source, "channel_id", None) == channel_id or source_matches_thread_root)
        and getattr(source, "owner", None) == user and not getattr(source, "is_bot_message", False) and _text(source) == question
    )


def _send_once_as_student_bot(*, channel_id: str, bot, reply_id: str, reply: str) -> None:
    """Persist a deterministic reply under the verified bot identity for replay safety."""
    expected = {"channel_id": channel_id, "is_bot_message": 1, "bot": bot.raven_user, "text": reply, "message_batch_id": reply_id}
    existing = frappe.db.get_value("Raven Message", reply_id, list(expected))
    if existing:
        _assert_same_reply(existing, expected)
        return
    message = frappe.get_doc({"doctype": "Raven Message", "name": reply_id, **expected, "message_type": "Text"})
    try:
        message.insert(ignore_permissions=True, set_name=reply_id)
    except frappe.DuplicateEntryError:
        existing = frappe.db.get_value("Raven Message", reply_id, list(expected))
        if not existing:
            raise
        _assert_same_reply(existing, expected)


def _assert_same_reply(existing, expected: dict) -> None:
    if dict(zip(expected, existing, strict=True)) != expected:
        raise frappe.ValidationError("deterministic Raven reply ID conflicts with different message data")


def _feature_enabled() -> bool:
    return bool(frappe.conf.get("raven_chat_bridge_enabled"))


def _queue_name() -> str:
    value = frappe.conf.get("raven_chat_bridge_queue", "ai_chat")
    if not isinstance(value, str) or value != "ai_chat":
        raise frappe.ValidationError("raven_chat_bridge_queue must be ai_chat")
    return value


def _text(doc) -> str:
    value = doc.get("text") if isinstance(doc, dict) else getattr(doc, "text", None)
    return frappe.utils.strip_html_tags(value).strip() if isinstance(value, str) else ""


def _safe_raven_html(reply: str) -> str:
    return "<p>" + escape(reply).replace("\n", "<br>") + "</p>"


def _service_url() -> str:
    value = frappe.conf.get("raven_chat_service_url")
    if not isinstance(value, str) or not value:
        raise frappe.ValidationError("raven_chat_service_url must be configured")
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
        raise frappe.ValidationError("raven_chat_service_url is invalid")
    if parsed.scheme == "https":
        return value.rstrip("/")
    if (
        parsed.scheme == "http"
        and frappe.conf.get("raven_chat_bridge_allow_private_http")
        and _is_configured_private_http_host(parsed.hostname)
    ):
        return value.rstrip("/")
    raise frappe.ValidationError("raven_chat_service_url must use HTTPS or the configured private service")


def _is_configured_private_http_host(hostname: str) -> bool:
    configured = frappe.conf.get("raven_chat_bridge_private_http_host", "rag-chat-api")
    if not isinstance(configured, str) or not configured or hostname != configured:
        return False
    if hostname == "rag-chat-api":
        return True
    try:
        address = ip_address(hostname)
    except ValueError:
        return False
    return address.is_private or address in ip_network("100.64.0.0/10")


def _service_token() -> str:
    value = frappe.conf.get("raven_chat_service_token")
    if not isinstance(value, str) or len(value) < 32:
        raise frappe.ValidationError("raven_chat_service_token must be configured")
    return value


def _session_owner_for_thread(channel_id: str) -> str:
    """Derive owner identity from Frappe's session, never request parameters."""
    if not isinstance(channel_id, str) or not channel_id.strip() or len(channel_id) > 255:
        raise frappe.ValidationError("Raven channel is invalid")
    user = getattr(frappe.session, "user", None)
    if not isinstance(user, str) or not user:
        raise frappe.PermissionError("An authenticated student session is required")
    if _authorized_thread_bot(user, channel_id) is None:
        raise frappe.PermissionError("Raven thread is not this student's assistant")
    return user


def _service_json(method: str, path: str, payload: dict) -> dict:
    """Use the configured server-only S2S route without surfacing upstream detail."""
    request = getattr(requests, method, None)
    if not callable(request):
        raise frappe.ValidationError("Raven chat service client is unavailable")
    try:
        response = request(
            f"{_service_url()}{path}",
            headers={"Authorization": f"Bearer {_service_token()}"},
            json=payload,
            timeout=(10, _acceptance_timeout()),
        )
    except requests.RequestException:
        raise frappe.ValidationError("Raven chat service is unavailable") from None
    if not 200 <= response.status_code < 300:
        raise frappe.ValidationError("Raven chat service rejected the request")
    try:
        body = response.json()
    except ValueError:
        raise frappe.ValidationError("Raven chat service returned an invalid response") from None
    if not isinstance(body, dict):
        raise frappe.ValidationError("Raven chat service returned an invalid response")
    return body


def _require_uuid(value: str, label: str) -> None:
    if not isinstance(value, str):
        raise frappe.ValidationError(f"{label} is invalid")
    try:
        UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise frappe.ValidationError(f"{label} is invalid") from None


def _acceptance_timeout() -> int:
    value = frappe.conf.get("raven_chat_job_acceptance_timeout_seconds", 20)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise frappe.ValidationError("raven_chat_job_acceptance_timeout_seconds must be an integer") from None
    if not 1 <= value <= 60:
        raise frappe.ValidationError("raven_chat_job_acceptance_timeout_seconds must be 1..60")
    return value


def _handoff_job_timeout() -> int:
    return _acceptance_timeout() + 15


def _assert_job_receipt(payload, *, channel_id: str, question_id: str) -> str:
    if not isinstance(payload, dict):
        raise frappe.ValidationError("Raven chat job acceptance returned an invalid response")
    job_id = payload.get("job_id")
    reply_id = payload.get("reply_message_id")
    status = payload.get("status")
    if (
        not isinstance(job_id, str)
        or job_id != _stable_identifier("raven-job-v1", channel_id, question_id)
        or not isinstance(reply_id, str)
        or reply_id != _stable_identifier("raven-reply-v1", channel_id, question_id)
        or not isinstance(status, str)
        or not status
    ):
        raise frappe.ValidationError("Raven chat job acceptance returned an invalid response")
    return job_id


def _stable_identifier(kind: str, channel_id: str, question_message_id: str) -> str:
    return str(
        uuid5(
            _RAVEN_PERSISTENCE_NAMESPACE,
            json.dumps(
                [kind, _raven_site(), channel_id.strip(), question_message_id.strip()],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
    )


def _raven_site() -> str:
    site = getattr(getattr(frappe, "local", None), "site", None)
    if not isinstance(site, str) or not site.strip():
        raise frappe.ValidationError("Raven bridge site identity is required")
    return site.strip()


def _require_callback_request() -> None:
    request = getattr(frappe, "request", None)
    if request is not None and getattr(request, "method", "POST") != "POST":
        raise frappe.PermissionError("Raven callback requires POST")
    headers = getattr(request, "headers", None)
    content_length = headers.get("Content-Length") if headers is not None else None
    if content_length is not None:
        try:
            valid_length = 0 <= int(content_length) <= 131072
        except (TypeError, ValueError):
            valid_length = False
        if not valid_length:
            raise frappe.ValidationError("Raven callback body is invalid")
    supplied = headers.get("X-Raven-Callback-Token") if headers is not None else None
    expected = frappe.conf.get("raven_chat_callback_token")
    if not isinstance(supplied, str) or not isinstance(expected, str) or len(expected) < 32:
        raise frappe.PermissionError("Raven callback is unauthorized")
    if not hmac.compare_digest(supplied, expected):
        raise frappe.PermissionError("Raven callback is unauthorized")


def _required_callback_text(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
        raise frappe.ValidationError(f"Raven callback {name} is invalid")
    return value


def _question_digest(question: str) -> str:
    return sha256(question.encode("utf-8")).hexdigest()


def _mark_handoff_pending(question_id: str, question: str, *, channel_id: str, source=None) -> None:
    require_message_handoff_custom_fields()
    digest = _question_digest(question)
    existing = frappe.db.get_value("Raven Message", question_id, HANDOFF_QUESTION_DIGEST_FIELD)
    if existing and existing != digest:
        _set_handoff_state(question_id, "stale_source")
        return
    values = {
        HANDOFF_STATE_FIELD: "pending",
        HANDOFF_CHANNEL_FIELD: channel_id,
        HANDOFF_QUESTION_DIGEST_FIELD: digest,
        HANDOFF_ATTEMPTS_FIELD: 0,
    }
    if source is not None:
        for field, value in values.items():
            setattr(source, field, value)
    frappe.db.set_value("Raven Message", question_id, values, update_modified=False)


def _source_digest_matches(question_id: str, question: str) -> bool:
    stored = frappe.db.get_value("Raven Message", question_id, HANDOFF_QUESTION_DIGEST_FIELD)
    return isinstance(stored, str) and hmac.compare_digest(stored, _question_digest(question))


def _source_digest_is_current(question_id: str) -> bool:
    source = frappe.get_doc("Raven Message", question_id)
    return _source_digest_matches(question_id, _text(source))


def _increment_handoff_attempts(question_id: str) -> int:
    raw = frappe.db.get_value("Raven Message", question_id, HANDOFF_ATTEMPTS_FIELD)
    try:
        attempts = int(raw or 0)
    except (TypeError, ValueError):
        attempts = 0
    attempts += 1
    frappe.db.set_value("Raven Message", question_id, HANDOFF_ATTEMPTS_FIELD, attempts, update_modified=False)
    return attempts


def _set_handoff_state(question_id: str, state: str, *, job_id: str | None = None) -> None:
    values = {HANDOFF_STATE_FIELD: state}
    if job_id is not None:
        values[HANDOFF_JOB_ID_FIELD] = job_id
    frappe.db.set_value("Raven Message", question_id, values, update_modified=False)


def _mark_accepted(question_id: str, job_id: str) -> None:
    """CAS acceptance so a racing delivered callback is never downgraded."""
    frappe.db.sql(
        f"""UPDATE `tabRaven Message`
        SET `{HANDOFF_STATE_FIELD}`=%s, `{HANDOFF_JOB_ID_FIELD}`=%s, `{HANDOFF_NEXT_ATTEMPT_FIELD}`=NULL
        WHERE `name`=%s AND `{HANDOFF_STATE_FIELD}` IN ('pending', 'retryable')""",
        ("accepted", job_id, question_id),
    )


def _mark_acceptance_status(question_id: str, attempts: int, status_code: int) -> None:
    if status_code in {400, 401, 403, 404, 409, 422}:
        _set_handoff_state(question_id, "failed")
        return
    _mark_retryable(question_id, attempts)


def _mark_retryable(question_id: str, attempts: int) -> None:
    if attempts >= _MAX_HANDOFF_ATTEMPTS:
        _set_handoff_state(question_id, "failed")
        return
    delay_seconds = min(300 * (2 ** (attempts - 1)), 3600)
    next_attempt = frappe.utils.now_datetime() + timedelta(seconds=delay_seconds)
    frappe.db.set_value(
        "Raven Message",
        question_id,
        {HANDOFF_STATE_FIELD: "retryable", HANDOFF_NEXT_ATTEMPT_FIELD: next_attempt},
        update_modified=False,
    )


def _raise_stale_source() -> None:
    _raise_callback_status(409, "stale_source")


def _callback_source_or_404(question_message_id: str):
    try:
        return frappe.get_doc("Raven Message", question_message_id)
    except Exception as exc:
        if exc.__class__.__name__ in {"DoesNotExistError", "KeyError"}:
            _raise_callback_status(404, "not_found")
        raise


def _raise_callback_status(status_code: int, message: str) -> None:
    local = getattr(frappe, "local", None)
    response = getattr(local, "response", None)
    if isinstance(response, dict):
        response["http_status_code"] = status_code
    if status_code == 403:
        raise frappe.PermissionError(message)
    raise frappe.ValidationError(message)
