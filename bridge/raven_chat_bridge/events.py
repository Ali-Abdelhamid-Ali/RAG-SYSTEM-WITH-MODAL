"""A narrowly scoped Frappe-to-RAG bridge for verified student Raven threads."""

from __future__ import annotations

from . import pilot_scope, library_selection, native_feedback
from .browser_handoff import browser_dispatch_enabled, announce_pending

import hmac
import json
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape, unescape
from ipaddress import ip_address, ip_network
from math import exp, isfinite
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import frappe
import requests

from .library_selection import bind_library_course_after_acceptance, bound_library_course, capture_library_selection_for_source, saved_library_selection, source_library_selection
from .provisioning import (
    HANDOFF_ATTEMPTS_FIELD,
    HANDOFF_CHANNEL_FIELD,
    HANDOFF_JOB_ID_FIELD,
    HANDOFF_NEXT_ATTEMPT_FIELD,
    HANDOFF_QUESTION_DIGEST_FIELD,
    HANDOFF_SOURCE_REVISION_FIELD,
    HANDOFF_STATE_FIELD,
    STUDENT_USER_FIELD,
    _assert_student_bot,
    has_configured_student_role,
    has_required_student_record,
    require_message_handoff_custom_fields,
    require_student_eligibility,
)
from .service_auth import (
    BridgeServiceAuthError,
    BridgeServiceAuthUnavailable,
    json_bytes,
    service_purpose,
    signed_headers,
    verify_frappe_request,
)
from .stream_relay import raven_ui_terminal
from .timing import BridgeTiming
from .transport_tls import bridge_tls_verify

# This is the same durable, non-secret identifier used by the API persistence
# adapter.  Keeping the source-message-derived IDs identical on both trusted
# servers lets the bridge reject a callback for a different Raven message.
_RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")
_MAX_HANDOFF_ATTEMPTS = 5
_RECONCILE_BATCH_SIZE = 25
_REPLY_CITATION_RECEIPT_GRACE_SECONDS = 5


def enqueue_student_message(doc, method=None) -> None:
    """Enqueue a human message only after validating its student-owned AI thread."""
    if not _feature_enabled():
        return
    channel_id = getattr(doc, "channel_id", None)
    user = getattr(doc, "owner", None)
    if (
        not isinstance(channel_id, str)
        or not isinstance(user, str)
        or getattr(doc, "is_bot_message", False)
        or not _is_text_message(doc)
    ):
        return
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None:
        return
    question = _text(doc)
    if not question:
        return
    # Consume a batch-bound selection before the handoff marker/job is created.
    # A second hook caller sees the persisted source snapshot and cannot consume
    # another tab's token.
    capture_library_selection_for_source(doc)
    enqueue_verified_handoff(
        channel_id=channel_id, user=user, question_id=doc.name, question=question,
        source=doc, source_revision=1,
    )


def enqueue_edited_student_message(doc, method=None) -> None:
    """Accept a new immutable handoff revision only for a real student text edit.

    Raven invokes ``on_update`` for reactions, metadata changes, AI streaming,
    and the sticky ``is_edited`` flag.  The before-save document and the exact
    bridge text normalization are therefore the sole edit evidence.
    """
    if not _feature_enabled() or getattr(doc, "is_bot_message", False) or not _is_text_message(doc):
        return
    try:
        pilot_scope.require_channel(getattr(doc, "owner", None), getattr(doc, HANDOFF_CHANNEL_FIELD, None))
    except frappe.PermissionError:
        return
    before = _document_before_save(doc)
    if before is None:
        return
    old_question, question = _text(before), _text(doc)
    if not old_question or not question or hmac.compare_digest(_question_digest(old_question), _question_digest(question)):
        return
    channel_id = getattr(doc, HANDOFF_CHANNEL_FIELD, None)
    user = getattr(doc, "owner", None)
    if not isinstance(channel_id, str) or not isinstance(user, str) or _authorized_thread_bot(user, channel_id) is None:
        return
    if not _verify_question(channel_id, user, doc.name, question):
        return
    revision = _claim_edited_revision(
        question_id=doc.name, old_question=old_question, question=question, channel_id=channel_id, source=doc,
    )
    if revision is None:
        # An earlier deployment can leave a stored revision marker tied to text
        # that no longer matches the current Raven record.  Do not repair or enqueue
        # it speculatively: record a safe, visible terminal diagnostic instead.
        BridgeTiming.start(source_id=doc.name).record(stage="source_revision", status="stale_source")
        return
    _enqueue_handoff(
        channel_id=channel_id, user=user, question_id=doc.name, question=question, source_revision=revision,
    )


def enqueue_verified_handoff(
    *, channel_id: str, user: str, question_id: str, question: str, source=None, source_revision: int = 0
) -> None:
    """Record native-source recovery state, then enqueue short API acceptance."""
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
        return
    source_revision = _valid_source_revision(source_revision)
    if browser_dispatch_enabled():
        from .browser_library import capture_source_preference
        capture_source_preference(source=source, owner=user, channel=channel_id, question=question)
    _mark_handoff_pending(
        question_id, question, channel_id=channel_id, source=source, source_revision=source_revision,
    )
    _enqueue_handoff(
        channel_id=channel_id, user=user, question_id=question_id, question=question, source_revision=source_revision,
    )


def _enqueue_handoff(*, channel_id: str, user: str, question_id: str, question: str, source_revision: int) -> None:
    """Queue one already-claimed source revision after the current transaction commits."""
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
        return
    if browser_dispatch_enabled():
        announce_pending(user=user, channel_id=channel_id, question_id=question_id, source_revision=source_revision)
        return
    timing = BridgeTiming.start(
        job_id=_job_identifier(channel_id, question_id, source_revision), source_id=question_id,
    )
    try:
        frappe.enqueue(
            "raven_chat_bridge.events.call_chat_service", queue=_queue_name(), enqueue_after_commit=True,
            job_name=f"raven-chat:{channel_id}:{question_id}:{source_revision}", channel_id=channel_id, user=user,
            question_id=question_id, question=question, source_revision=source_revision, timeout=_handoff_job_timeout(),
        )
    except Exception:
        timing.record(stage="source_handoff", status="failed")
        raise
    timing.record(stage="source_handoff", status="queued")


def call_chat_service(*, channel_id: str, user: str, question_id: str, question: str, source_revision: int = 0) -> None:
    """Submit one verified Raven message for durable asynchronous processing.

    This Frappe worker waits only for the API's durable 202 acceptance.  It
    never waits for MedMo, and a later delivery callback is the only path that
    writes the assistant's native Raven message.
    """
    if browser_dispatch_enabled():
        return
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
        return
    timing = BridgeTiming.start(
        job_id=_job_identifier(channel_id, question_id, source_revision), source_id=question_id,
    )
    if not _source_revision_is_current(question_id, question, source_revision):
        # A legacy revision has no later revision marker to protect. Preserve
        # its old terminal diagnostic, but never let an obsolete worker mutate
        # the state of an edited source revision.
        if _stored_source_revision(question_id) == source_revision:
            _set_handoff_state(question_id, "stale_source", source_revision=source_revision)
        timing.record(stage="s2s_accept", status="stale_source")
        return
    bot = _authorized_request(channel_id, user, question_id, question)
    if bot is None:
        _set_handoff_state(question_id, "failed", source_revision=source_revision)
        timing.record(stage="s2s_accept", status="denied")
        return
    attempts = _increment_handoff_attempts(question_id, source_revision=source_revision)
    if attempts is None:
        timing.record(stage="s2s_accept", status="stale_source")
        return
    try:
        payload = {
            "owner_user_id": user, "channel_id": channel_id, "question_message_id": question_id,
            "source_revision": source_revision, "question": question,
        }
        source = frappe.get_doc("Raven Message", question_id)
        selection = source_library_selection(source)
        if selection is not None:
            payload["library_selection"] = selection
        image_attachment_id = _batch_image_attachment_id(source, owner_user_id=user)
        if image_attachment_id is not None:
            # M13 T15: no selection here is normal in the no-patch MVP -- the
            # student picks courses with chat commands and the API rebuilds
            # the selection (with this image) from the conversation's choice.
            payload["image_attachment_id"] = image_attachment_id
        body = json_bytes(payload)
        url = f"{_service_url()}/v1/raven/jobs"
        response = requests.post(
            url,
            headers=_outbound_headers(
                method="POST", url=url, purpose=service_purpose("jobs"), user=user,
                channel_id=channel_id, body=body,
            ),
            data=body,
            timeout=(10, _acceptance_timeout()),
            verify=bridge_tls_verify(), allow_redirects=False,
        )
    except requests.RequestException:
        _mark_retryable(question_id, attempts, source_revision=source_revision)
        timing.record(stage="s2s_accept", status="request_failed")
        return
    if response.status_code != 202:
        _mark_acceptance_status(question_id, attempts, response.status_code, source_revision=source_revision)
        timing.record(stage="s2s_accept", status=f"http_{response.status_code}")
        return
    try:
        payload = response.json()
    except ValueError:
        _mark_retryable(question_id, attempts, source_revision=source_revision)
        timing.record(stage="s2s_accept", status="invalid_response")
        return
    try:
        job_id = _assert_job_receipt(
            payload, channel_id=channel_id, question_id=question_id, source_revision=source_revision,
        )
    except frappe.ValidationError:
        _mark_retryable(question_id, attempts, source_revision=source_revision)
        timing.record(stage="s2s_accept", status="invalid_receipt")
        return
    _mark_accepted(question_id, job_id, source_revision=source_revision)
    if selection is not None:
        bind_library_course_after_acceptance(channel_id, selection)
    timing.record(stage="s2s_accept", status="accepted")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def deliver_job_result(
    *,
    job_id: str | None = None,
    owner_user_id: str | None = None,
    channel_id: str | None = None,
    question_message_id: str | None = None,
    source_revision: int = 0,
    reply_message_id: str | None = None,
    reply: str | None = None,
    question_digest: str | None = None,
    lms_access_contract: str | None = None,
    lms_source_lessons: list | None = None,
) -> dict[str, str]:
    """Accept an API-only result callback and insert its Raven reply once."""
    _required_callback_text(job_id, "job_id")
    _required_callback_text(owner_user_id, "owner_user_id")
    _required_callback_text(channel_id, "channel_id")
    _required_callback_text(question_message_id, "question_message_id")
    _required_callback_text(reply_message_id, "reply_message_id")
    _require_callback_request(
        purpose=service_purpose("result-write"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    if not isinstance(reply, str) or not reply.strip() or len(reply.encode("utf-8")) > 65535:
        raise frappe.ValidationError("Raven callback reply is required")
    if not isinstance(question_digest, str) or len(question_digest) != 64 or not question_digest.isascii():
        raise frappe.ValidationError("Raven callback question digest is invalid")
    source_revision = _valid_source_revision(source_revision)
    if job_id != _job_identifier(channel_id, question_message_id, source_revision):
        raise frappe.ValidationError("Raven callback job ID does not match its source")
    if reply_message_id != _reply_identifier(channel_id, question_message_id, source_revision):
        raise frappe.ValidationError("Raven callback reply ID does not match its source")

    timing = BridgeTiming.start(job_id=job_id, source_id=question_message_id)
    try:
        source, question = _locked_current_callback_source(
            question_message_id=question_message_id,
            source_revision=source_revision,
            question_digest=question_digest,
        )
        if source is None:
            _raise_stale_source()
        bot = _authorized_request(channel_id, owner_user_id, question_message_id, question)
        if bot is None:
            _raise_callback_status(403, "forbidden")
        from .lms_access import require_delivery_access
        require_delivery_access(owner_user_id, lms_access_contract, lms_source_lessons)
        raven_reply_message_id = _send_once_as_student_bot(
            channel_id=channel_id,
            bot=bot,
            reply_id=reply_message_id,
            reply=reply,
        )
        _set_handoff_state(question_message_id, "delivered", job_id=job_id, source_revision=source_revision)
    except Exception:
        timing.record(stage="callback_save", status="failed")
        raise
    timing.record(stage="callback_save", status="delivered")
    return {"job_id": job_id, "status": "delivered", "raven_reply_message_id": raven_reply_message_id}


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
    params = {"limit": page_size}
    if before is not None:
        params["before"] = before
    return _canonical_chat_json("get", user=user, channel_id=channel_id, suffix="/messages", params=params)


@frappe.whitelist(methods=["POST"])
def rename_chat(channel_id: str, title: str) -> dict:
    """Store an owner-selected title without changing Raven's root-message key."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(title, str):
        raise frappe.ValidationError("chat title is invalid")
    title = title.strip()
    if not title or len(title) > 255 or len(title.encode("utf-8")) > 255:
        raise frappe.ValidationError("chat title is invalid")
    return _canonical_chat_json("patch", user=user, channel_id=channel_id, suffix="", payload={"title": title})


@frappe.whitelist(methods=["POST"])
def set_message_feedback(
    channel_id: str,
    message_id: str,
    feedback: str | None = None,
    reason_code: str | None = None,
    detail: str | None = None,
    suggested_answer: str | None = None,
) -> dict:
    """Queue feedback in the same server-owned revision stream as native thumbs."""
    user = _session_owner_for_thread(channel_id)
    _require_native_identifier(message_id, "message ID")
    if feedback not in {"like", "dislike", None}:
        raise frappe.ValidationError("feedback must be like, dislike, or empty")
    if reason_code is not None and (
        not isinstance(reason_code, str) or not reason_code or len(reason_code) > 64
    ):
        raise frappe.ValidationError("feedback reason is invalid")
    if detail is not None and (
        not isinstance(detail, str) or len(detail.encode("utf-8")) > 2048
    ):
        raise frappe.ValidationError("feedback detail is invalid")
    if suggested_answer is not None and (
        not isinstance(suggested_answer, str)
        or not suggested_answer.strip()
        or len(suggested_answer.encode("utf-8")) > 12_000
    ):
        raise frappe.ValidationError("suggested answer is invalid")
    payload = {
        "feedback": feedback,
        "reason_code": reason_code,
        "detail": detail,
        "suggested_answer": suggested_answer,
    }
    return native_feedback.set_intent(message_id, owner=user, channel_id=channel_id, payload=payload)


@frappe.whitelist(methods=["POST"])
def record_chat_event(channel_id: str, ui_session_id: str, event_id: str, event_type: str) -> dict:
    """Forward one bounded native UI event after deriving the Raven owner server-side.

    UI session and event identifiers are opaque idempotency identifiers only;
    browser code never supplies an owner, role, or timestamp.
    """
    user = _session_owner_for_thread(channel_id)
    _require_uuid(ui_session_id, "UI session ID")
    _require_uuid(event_id, "event ID")
    if event_type not in {"open", "focus", "blur", "close"}:
        raise frappe.ValidationError("chat event type is invalid")
    return _canonical_chat_json(
        "post", user=user, channel_id=channel_id, suffix="/events",
        payload={"ui_session_id": ui_session_id, "event_id": event_id, "event_type": event_type},
    )


@frappe.whitelist(methods=["POST"])
def approve_memory_fact(
    channel_id: str, source_message_id: str, fact: str | None = None, kind: str = "preference"
) -> dict:
    """Forward a student's explicit fact approval after source/thread verification."""
    user = _session_owner_for_thread(channel_id)
    if kind not in {"preference", "profile"}:
        raise frappe.ValidationError("memory kind is invalid")
    if not isinstance(source_message_id, str) or not source_message_id or len(source_message_id) > 255:
        raise frappe.ValidationError("memory source is invalid")
    source = frappe.get_doc("Raven Message", source_message_id)
    if not _verify_question(channel_id, user, source_message_id, _text(source)):
        raise frappe.PermissionError("memory source is not in this student thread")
    # ``fact`` remains a temporary Frappe action argument for backwards UI
    # invocation compatibility.  The canonical service deliberately ignores
    # it and derives durable content from the verified native source message.
    return _canonical_chat_json(
        "post", user=user, channel_id=channel_id, suffix="/memory/facts",
        payload={"source": "native", "native_source_message_id": source_message_id, "kind": kind.strip()},
    )


@frappe.whitelist(methods=["POST"])
def forget_memory_fact(channel_id: str, fact_id: str) -> dict:
    """Forward explicit forgetting only from an authenticated owner's AI thread."""
    user = _session_owner_for_thread(channel_id)
    _require_uuid(fact_id, "memory fact ID")
    return _canonical_chat_json(
        "delete", user=user, channel_id=channel_id, suffix=f"/memory/facts/{fact_id}"
    )


@frappe.whitelist(methods=["POST"])
def handoff_status(channel_id: str, question_message_id: str) -> dict[str, object]:
    """Expose only safe native handoff state to the authenticated thread owner."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(question_message_id, str) or not question_message_id or len(question_message_id) > 255:
        raise frappe.ValidationError("handoff source is invalid")
    source = frappe.get_doc("Raven Message", question_message_id)
    if not _verify_question(channel_id, user, question_message_id, _text(source)):
        raise frappe.PermissionError("handoff source is not in this student thread")
    source_revision = getattr(source, HANDOFF_SOURCE_REVISION_FIELD, 0)
    source_revision = _valid_source_revision(source_revision)
    local_state = getattr(source, HANDOFF_STATE_FIELD, None)
    job_id = getattr(source, HANDOFF_JOB_ID_FIELD, None)
    if local_state in {"failed", "stale_source"} or not isinstance(job_id, str) or not job_id:
        return {"status": local_state or "handoff_pending", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    try:
        status = _service_json(
            "post",
            "/v1/raven/jobs/status",
            {
                "owner_user_id": user,
                "channel_id": channel_id,
                "question_message_id": question_message_id,
                "source_revision": source_revision,
            },
            purpose=service_purpose("jobs"), user=user, channel_id=channel_id,
        )
    except frappe.ValidationError:
        # Do not present local acceptance as completion when the ledger cannot
        # be read.  The student can see that delivery is still uncertain.
        return {"status": "unavailable", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    if status.get("job_id") != job_id or not isinstance(status.get("status"), str):
        return {"status": "unavailable", "job_id": job_id, "attempts": getattr(source, HANDOFF_ATTEMPTS_FIELD, 0) or 0}
    result: dict[str, object] = {
        "status": status["status"],
        "job_id": job_id,
        "updated_at": status.get("updated_at"),
    }
    terminal = _safe_terminal_answer_metadata(status.get("terminal"))
    if terminal is not None:
        result["terminal"] = terminal
    return result


@frappe.whitelist(methods=["POST"])
def library_citations(channel_id: str, question_message_id: str) -> dict:
    """Return only display-safe durable citations for one delivered question."""
    user = _session_owner_for_thread(channel_id)
    if not isinstance(question_message_id, str) or not question_message_id or len(question_message_id) > 255:
        raise frappe.ValidationError("handoff source is invalid")
    source = frappe.get_doc("Raven Message", question_message_id)
    if not _verify_question(channel_id, user, question_message_id, _text(source)):
        raise frappe.PermissionError("handoff source is not in this student thread")
    revision = _valid_source_revision(getattr(source, HANDOFF_SOURCE_REVISION_FIELD, 0))
    response = _service_json(
        "post", "/v1/raven/jobs/citations",
        {"owner_user_id": user, "channel_id": channel_id, "question_message_id": question_message_id, "source_revision": revision},
        purpose=service_purpose("jobs"), user=user, channel_id=channel_id,
    )
    citations = response.get("citations")
    if (
        not isinstance(citations, list)
        or response.get("state", "available") not in {"pending", "available", "none"}
        or set(response) - {"state", "citations"}
    ):
        raise frappe.ValidationError("citation response is invalid")
    safe: list[dict[str, object]] = []
    for item in citations:
        if not isinstance(item, dict) or set(item) not in (
            {"label", "title", "page_number_zero_based", "rank", "scope"},
            {"label", "title", "page_number_zero_based", "page_numbers_zero_based", "rank", "scope"},
            {"label", "title", "page_numbers_zero_based", "rank", "scope"},
        ):
            raise frappe.ValidationError("citation response is invalid")
        label = item["label"]
        title = item["title"]
        # The API omits the null scalar for a valid cross-page citation.
        page = item.get("page_number_zero_based")
        pages = item.get("page_numbers_zero_based")
        if "page_number_zero_based" not in item and pages is None:
            raise frappe.ValidationError("citation response is invalid")
        rank = item["rank"]
        scope = item["scope"]
        if not (isinstance(label, str) and label.startswith("S") and label[1:].isdigit() and isinstance(title, str) and title.strip()
                and (page is None or (isinstance(page, int) and not isinstance(page, bool) and page >= 0))
                and _valid_citation_pages(page, pages)
                and isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1 and scope in {"public", "private"}):
            raise frappe.ValidationError("citation response is invalid")
        result = {"label": label, "title": title.strip(), "page_number_zero_based": page, "rank": rank, "scope": scope}
        if pages is not None:
            result["page_numbers_zero_based"] = pages
        safe.append(result)
    return {"citations": safe}


def _valid_citation_pages(page, value) -> bool:
    """Accept only a strictly increasing cross-page display projection."""

    return (
        value is None
        or (
            page is None
            and isinstance(value, list)
            and len(value) > 1
            and all(isinstance(page, int) and not isinstance(page, bool) and page >= 0 for page in value)
            and value == sorted(set(value))
        )
    )


@frappe.whitelist(methods=["POST"])
def library_citation_capability(channel_id: str) -> dict:
    """Tell the client whether one channel is this student's assistant thread.

    This is a local Frappe authorization check only; it does not query the API
    or inspect any reply. It prevents a history window from issuing citation
    lookups for ordinary bot messages in unrelated channels.
    """

    try:
        user = _session_owner_for_thread(channel_id)
    except frappe.PermissionError:
        return {"managed": False}
    return {"managed": _authorized_thread_bot(user, channel_id) is not None}


@frappe.whitelist(methods=["POST"])
def library_citations_for_reply(channel_id: str, reply_message_id: str) -> dict:
    """Return safe durable citations for one verified assistant reply.

    The reply is checked against the current student thread and assigned bot
    before the bridge signs its S2S lookup. The API repeats the exact
    owner/site/channel/reply binding against the delivered durable job.
    """

    user = _session_owner_for_thread(channel_id)
    if not isinstance(reply_message_id, str) or not reply_message_id or len(reply_message_id) > 255:
        raise frappe.ValidationError("assistant reply is invalid")
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None:
        raise frappe.PermissionError("assistant thread is not available")
    reply = frappe.get_doc("Raven Message", reply_message_id)
    if (
        getattr(reply, "channel_id", None) != channel_id
        or not getattr(reply, "is_bot_message", False)
        or getattr(reply, "bot", None) != getattr(bot, "raven_user", None)
    ):
        raise frappe.PermissionError("assistant reply is not in this student thread")
    response = _service_json(
        "post",
        "/v1/raven/jobs/citations/reply",
        {"owner_user_id": user, "channel_id": channel_id, "reply_message_id": reply_message_id},
        purpose=service_purpose("jobs"),
        user=user,
        channel_id=channel_id,
    )
    citations = response.get("citations")
    if (
        not isinstance(citations, list)
        or response.get("state", "available") not in {"pending", "available", "none"}
        or set(response) - {"state", "citations"}
    ):
        raise frappe.ValidationError("citation response is invalid")
    safe: list[dict[str, object]] = []
    for item in citations:
        if not isinstance(item, dict) or set(item) not in (
            {"label", "title", "page_number_zero_based", "rank", "scope"},
            {"label", "title", "page_number_zero_based", "page_numbers_zero_based", "rank", "scope"},
            {"label", "title", "page_numbers_zero_based", "rank", "scope"},
        ):
            raise frappe.ValidationError("citation response is invalid")
        label = item["label"]
        title = item["title"]
        # The API omits the null scalar for a valid cross-page citation.
        page = item.get("page_number_zero_based")
        pages = item.get("page_numbers_zero_based")
        if "page_number_zero_based" not in item and pages is None:
            raise frappe.ValidationError("citation response is invalid")
        rank = item["rank"]
        scope = item["scope"]
        if not (
            isinstance(label, str)
            and label.startswith("S")
            and label[1:].isdigit()
            and isinstance(title, str)
            and title.strip()
            and (page is None or (isinstance(page, int) and not isinstance(page, bool) and page >= 0))
            and _valid_citation_pages(page, pages)
            and isinstance(rank, int)
            and not isinstance(rank, bool)
            and rank >= 1
            and scope in {"public", "private"}
        ):
            raise frappe.ValidationError("citation response is invalid")
        result = {"label": label, "title": title.strip(), "page_number_zero_based": page, "rank": rank, "scope": scope}
        if pages is not None:
            result["page_numbers_zero_based"] = pages
        safe.append(result)
    state = response.get("state", "available")
    # Raven writes the deterministic reply before the API commits its delivery
    # receipt. For this narrowly bounded window, keep a verified reply pending
    # rather than caching an absence which could become permanently invisible.
    if state == "none" and _reply_is_within_citation_receipt_grace(reply):
        state = "pending"
    return {"state": state, "citations": safe}


@frappe.whitelist(methods=["POST"])
def library_relevance_for_reply(channel_id: str, reply_message_id: str, target_owner_user_id: str | None = None) -> dict:
    """Inspect an explicitly selected student's thread under privileged authority."""

    session_user = getattr(frappe.session, "user", None)
    if not isinstance(session_user, str) or not session_user or session_user == "Guest" or (
        session_user != "Administrator" and "System Manager" not in frappe.get_roles(session_user)
    ):
        raise frappe.PermissionError("developer diagnostics require System Manager access")
    if target_owner_user_id is None:
        user = _session_owner_for_thread(channel_id)
    else:
        if not isinstance(channel_id, str) or not channel_id.strip() or len(channel_id) > 255:
            raise frappe.ValidationError("Raven channel is invalid")
        if not isinstance(target_owner_user_id, str) or not target_owner_user_id or len(target_owner_user_id) > 255:
            raise frappe.ValidationError("diagnostic target owner is invalid")
        require_student_eligibility(target_owner_user_id)
        user = target_owner_user_id
        pair = _student_and_bot(user)
        if pair is None or not _has_current_channel_access(user, pair[0], channel_id):
            raise frappe.PermissionError("diagnostic target thread is not available")
    if not isinstance(reply_message_id, str) or not reply_message_id or len(reply_message_id) > 255:
        raise frappe.ValidationError("assistant reply is invalid")
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None:
        raise frappe.PermissionError("assistant thread is not available")
    reply = frappe.get_doc("Raven Message", reply_message_id)
    if (
        getattr(reply, "channel_id", None) != channel_id
        or not getattr(reply, "is_bot_message", False)
        or getattr(reply, "bot", None) != getattr(bot, "raven_user", None)
    ):
        raise frappe.PermissionError("assistant reply is not in this student thread")
    response = _service_json(
        "post", "/v1/raven/jobs/relevance/reply",
        {"owner_user_id": user, "channel_id": channel_id, "reply_message_id": reply_message_id},
        purpose=service_purpose("jobs"), user=user, channel_id=channel_id,
    )
    if set(response) - {"state", "sources"} or response.get("state") not in {"pending", "available", "none"}:
        raise frappe.ValidationError("relevance response is invalid")
    sources = response.get("sources")
    if not isinstance(sources, list):
        raise frappe.ValidationError("relevance response is invalid")
    safe: list[dict[str, object]] = []
    for item in sources:
        if not isinstance(item, dict) or set(item) not in (
            {"label"}, {"label", "reranker_score", "reranker_relevance", "reranker_relevance_transform"},
        ):
            raise frappe.ValidationError("relevance response is invalid")
        label = item.get("label")
        if not isinstance(label, str) or not label.startswith("S") or not label[1:].isdigit():
            raise frappe.ValidationError("relevance response is invalid")
        result: dict[str, object] = {"label": label}
        if len(item) > 1:
            raw, relevance, transform = item.get("reranker_score"), item.get("reranker_relevance"), item.get("reranker_relevance_transform")
            if (
                isinstance(raw, bool) or not isinstance(raw, (int, float)) or not isfinite(float(raw))
                or isinstance(relevance, bool) or not isinstance(relevance, (int, float)) or not 0 <= float(relevance) <= 1
                or transform != "sigmoid-v1"
            ):
                raise frappe.ValidationError("relevance response is invalid")
            score = float(raw)
            expected = 1.0 / (1.0 + exp(-score)) if score >= 0 else exp(score) / (1.0 + exp(score))
            if abs(float(relevance) - expected) > 1e-12:
                raise frappe.ValidationError("relevance response is invalid")
            result.update({"reranker_score": score, "reranker_relevance": float(relevance), "reranker_relevance_transform": transform})
        safe.append(result)
    return {"state": response["state"], "sources": safe}


@frappe.whitelist(methods=["POST"])
def answer_completion_for_reply(channel_id: str, reply_message_id: str) -> dict:
    """Return the finite terminal decision for one visible managed reply.

    This uses the same exact owner/channel/bot checks as citation lookup. It
    never returns answer text, source information, paths, or model metadata.
    """

    user = _session_owner_for_thread(channel_id)
    if not isinstance(reply_message_id, str) or not reply_message_id or len(reply_message_id) > 255:
        raise frappe.ValidationError("assistant reply is invalid")
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None:
        raise frappe.PermissionError("assistant thread is not available")
    reply = frappe.get_doc("Raven Message", reply_message_id)
    if (
        getattr(reply, "channel_id", None) != channel_id
        or not getattr(reply, "is_bot_message", False)
        or getattr(reply, "bot", None) != getattr(bot, "raven_user", None)
    ):
        raise frappe.PermissionError("assistant reply is not in this student thread")
    response = _service_json(
        "post",
        "/v1/raven/jobs/terminal/reply",
        {"owner_user_id": user, "channel_id": channel_id, "reply_message_id": reply_message_id},
        purpose=service_purpose("jobs"),
        user=user,
        channel_id=channel_id,
    )
    state = response.get("state")
    terminal = _safe_terminal_answer_metadata(response.get("terminal"))
    if state not in {"pending", "available", "none"} or set(response) - {"state", "terminal"}:
        raise frappe.ValidationError("terminal response is invalid")
    # Delivery inserts a reply just before its receipt binds the durable job.
    # A verified newly-created reply gets only this bounded display retry state;
    # it never starts a model continuation or a fresh answer job.
    if state == "none" and _reply_is_within_citation_receipt_grace(reply):
        state = "pending"
    return {"state": state, "terminal": terminal}


def _reply_is_within_citation_receipt_grace(reply, *, now: datetime | None = None) -> bool:
    """Whether a verified Raven reply can still be awaiting its API receipt.

    A missing or malformed creation timestamp never grants the temporary state.
    The caller already verified the exact student thread and assigned bridge bot.
    """
    created_at = getattr(reply, "creation", None)
    if not isinstance(created_at, datetime):
        return False
    created_at = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at.astimezone(timezone.utc)
    current = now or datetime.now(timezone.utc)
    elapsed = current - created_at
    return timedelta(0) <= elapsed <= timedelta(seconds=_REPLY_CITATION_RECEIPT_GRACE_SECONDS)


@frappe.whitelist(methods=["POST"])
def get_assistant_panel(channel_id: str) -> dict:
    """Load bounded native assistant metadata once when its thread panel opens."""
    try:
        user = _session_owner_for_thread(channel_id)
        parent_dm = False
    except frappe.PermissionError:
        # A verified parent DM can prepare a token for its first Text source,
        # but it has no assistant-thread history or mutable chat controls yet.
        try:
            user = library_selection.library_session_owner(channel_id)
        except frappe.PermissionError:
            return {"managed": False}
        parent_dm = True
    if parent_dm:
        return {"managed": True, "initial_library_chat": True, "chat": {"chat_id": channel_id, "title": "Study assistant", "title_source": "initial"}, "facts": [], "handoffs": [], "library_course_ref": None, "library_selection": saved_library_selection(channel_id)}
    header = _canonical_chat_json("get", user=user, channel_id=channel_id, suffix="")
    facts = _canonical_chat_json("get", user=user, channel_id=channel_id, suffix="/memory/facts")
    require_message_handoff_custom_fields()
    pending = frappe.get_all(
        "Raven Message",
        filters={HANDOFF_CHANNEL_FIELD: channel_id, HANDOFF_STATE_FIELD: ["in", ["pending", "retryable", "accepted"]]},
        fields=[
            "name",
            "owner",
            "is_bot_message",
            "message_type",
            "text",
            "creation",
            HANDOFF_STATE_FIELD,
            HANDOFF_JOB_ID_FIELD,
            HANDOFF_SOURCE_REVISION_FIELD,
            HANDOFF_ATTEMPTS_FIELD,
        ],
        order_by="creation desc",
        limit_page_length=10,
    )
    handoffs = []
    for pending_message in pending:
        if (
            pending_message.get("owner") != user
            or pending_message.get("is_bot_message")
            or not _is_text_message(pending_message)
        ):
            continue
        source_id = pending_message.get("name")
        state = pending_message.get(HANDOFF_STATE_FIELD)
        job_id = pending_message.get(HANDOFF_JOB_ID_FIELD)
        # The bridge marks a durable acceptance locally, but the worker can
        # later become uncertain without a callback to mutate Raven. Resolve
        # only the bounded visible accepted rows so the panel never presents a
        # stale "Queued" label or hides the student's cancel/recovery action.
        if state == "accepted" and isinstance(source_id, str) and isinstance(job_id, str) and job_id:
            observed = handoff_status(channel_id, source_id)
            state = observed.get("status", state)
        preview = _text(pending_message).strip().replace("\n", " ")
        if len(preview) > 160:
            preview = f"{preview[:159].rstrip()}…"
        handoffs.append(
            {
                "name": source_id,
                "question_preview": preview,
                "created_at": _rfc3339_utc(pending_message.get("creation")),
                HANDOFF_STATE_FIELD: state,
                HANDOFF_JOB_ID_FIELD: job_id,
                HANDOFF_ATTEMPTS_FIELD: pending_message.get(HANDOFF_ATTEMPTS_FIELD),
            }
        )
    return {"managed": True, "chat": header, "facts": facts.get("facts", []), "handoffs": handoffs,
            "library_course_ref": bound_library_course(channel_id), "library_selection": saved_library_selection(channel_id)}


def _rfc3339_utc(value) -> str | None:
    """Return only an explicit UTC timestamp for the native browser client."""
    if not isinstance(value, datetime):
        return None
    normalized = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return normalized.isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_terminal_answer_metadata(value) -> dict[str, str | None] | None:
    """Accept only the bounded API terminal projection for the Raven UI.

    The API's ``outside_sources`` (M5.3) is validated here and then projected
    by ``raven_ui_terminal`` for the frozen UI, which knows only the three
    earlier outcomes; the declaration itself is in the reply text.
    """

    if not isinstance(value, dict) or set(value) not in ({"outcome", "finish_reason", "fallback_status"}, {"outcome", "finish_reason", "fallback_status", "observation_kind"}):
        return None
    outcome = value.get("outcome")
    finish_reason = value.get("finish_reason")
    fallback_status = value.get("fallback_status")
    if outcome in {"no_context", "clarification"}:
        if finish_reason is not None or fallback_status != outcome:
            return None
    elif outcome == "model":
        if finish_reason not in {"stop", "length", "content_filter", "unknown"}:
            return None
        if fallback_status not in {"none", "reranker_fallback", "rewrite_fallback"}:
            return None
    elif outcome == "outside_sources":
        if finish_reason not in {"stop", "length", "content_filter", "unknown"}:
            return None
        if fallback_status not in {"none", "reranker_fallback", "rewrite_fallback", "no_context"}:
            return None
    else:
        return None
    observation_kind = value.get("observation_kind")
    if observation_kind is not None and (observation_kind != "visual_observation" or outcome != "model"):
        return None
    outcome, finish_reason, fallback_status = raven_ui_terminal(outcome, finish_reason, fallback_status)
    result = {
        "outcome": outcome,
        "finish_reason": finish_reason,
        "fallback_status": fallback_status,
    }
    if observation_kind is not None:
        result["observation_kind"] = observation_kind
    return result



def _is_text_message(value) -> bool:
    """Accept only Raven's student text messages as assistant handoff sources."""

    message_type = value.get("message_type") if isinstance(value, dict) else getattr(value, "message_type", None)
    return isinstance(message_type, str) and message_type.casefold() == "text"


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
        {
            "owner_user_id": user,
            "channel_id": channel_id,
            "question_message_id": question_message_id,
            "source_revision": _valid_source_revision(getattr(source, HANDOFF_SOURCE_REVISION_FIELD, 0)),
        },
        purpose=service_purpose("jobs"), user=user, channel_id=channel_id,
    )


def reconcile_pending_handoffs() -> None:
    """Requeue a bounded set of native messages that never reached API acceptance.

    Only bridge-marked pending messages are considered.  The normal ownership
    and source checks run again before each enqueue, so this does not inspect
    or route ordinary human Raven conversations.

    A disabled bridge does nothing here, before any schema check: the job is
    registered on every site the app is installed on, and with the bridge off
    (or switched off by ``after_migrate`` after a provisioning error) it must
    neither raise every five minutes nor send anything to the API.
    """
    if not _feature_enabled():
        return
    if browser_dispatch_enabled():
        return
    require_message_handoff_custom_fields()
    pilot_filters = {}
    if pilot_scope.enabled():
        current = pilot_scope.require_lms()
        if current["phase"] != "bound":
            return
        pilot_filters = {"owner": current["user"], HANDOFF_CHANNEL_FIELD: ["in", frappe.conf.get("raven_chat_bridge_pilot_thread_channels", [])]}
    fields = ["name", "owner", "text", HANDOFF_CHANNEL_FIELD, HANDOFF_SOURCE_REVISION_FIELD]
    if pilot_scope.enabled():
        fields.remove("text")
    candidates = frappe.get_all(
        "Raven Message",
        filters={HANDOFF_STATE_FIELD: "pending", **pilot_filters},
        fields=fields,
        order_by="creation asc",
        limit_page_length=_RECONCILE_BATCH_SIZE,
    )
    candidates += frappe.get_all(
        "Raven Message",
        filters={
            **pilot_filters,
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
        try:
            pilot_scope.require_channel(user, channel_id)
        except frappe.PermissionError:
            continue
        if pilot_scope.enabled():
            candidate["text"] = frappe.db.get_value("Raven Message", name, "text")
        question = _text(candidate)
        source_revision = candidate.get(HANDOFF_SOURCE_REVISION_FIELD)
        if not isinstance(name, str) or not name:
            continue
        if (
            not all(isinstance(value, str) and value for value in (channel_id, user))
            or not question
            or isinstance(source_revision, bool)
            or not isinstance(source_revision, int)
            or source_revision < 0
        ):
            _set_handoff_state(name, "failed", source_revision=source_revision if isinstance(source_revision, int) else None)
            continue
        if _authorized_request(channel_id, user, name, question) is None:
            _set_handoff_state(name, "failed", source_revision=source_revision)
            continue
        if not _source_revision_is_current(name, question, source_revision):
            continue
        frappe.enqueue(
            "raven_chat_bridge.events.call_chat_service",
            queue=_queue_name(),
            job_name=f"raven-chat:{channel_id}:{name}:{source_revision}",
            channel_id=channel_id,
            user=user,
            question_id=name,
            question=question,
            source_revision=source_revision,
            timeout=_handoff_job_timeout(),
        )


def initial_dm_bot(message):
    """Return the student's bot only for its verified, non-bot parent DM message."""
    user = getattr(message, "owner", None)
    channel_id = getattr(message, "channel_id", None)
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
        return None
    if (
        not isinstance(user, str) or not isinstance(channel_id, str)
        or getattr(message, "is_bot_message", False) or not _text(message)
    ):
        return None
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
        return None
    pair = _student_and_bot(user)
    if pair is None:
        return None
    student_raven_user, bot = pair
    if not _has_current_channel_access(user, student_raven_user, channel_id):
        return None
    channel = frappe.get_doc("Raven Channel", channel_id)
    return bot if _is_owned_parent_dm(channel, student_raven_user, bot) else None


def _authorized_request(channel_id: str, user: str, question_id: str, question: str):
    bot = _authorized_thread_bot(user, channel_id)
    if bot is None or not _verify_question(channel_id, user, question_id, question):
        return None
    return bot


def _authorized_thread_bot(user: str, channel_id: str):
    """Accept only an AI thread rooted in this student's own parent DM."""
    if not _feature_enabled():
        return None
    try:
        pilot_scope.require_channel(user, channel_id)
    except frappe.PermissionError:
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
    if not isinstance(parent_id, str) or not parent_id or not _has_current_channel_access(user, student_raven_user, parent_id):
        return None
    parent = frappe.get_doc("Raven Channel", parent_id)
    return bot if _is_owned_parent_dm(parent, student_raven_user, bot) else None


def _has_current_channel_access(user: str, raven_user_id: str, channel_id: str) -> bool:
    """Require a fresh membership row in addition to Raven's permission policy.

    ``frappe.has_permission`` can reuse process-local permission state.  The
    membership record is queried directly on every bridge authorization and
    makes removal effective for the next handoff, read, or relay subscription.
    """
    if not all(isinstance(value, str) and value for value in (user, raven_user_id, channel_id)):
        return False
    if not frappe.db.exists("Raven Channel Member", {"channel_id": channel_id, "user_id": raven_user_id}):
        return False
    return bool(frappe.has_permission("Raven Channel", "read", channel_id, user=user))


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
    if not has_required_student_record(user):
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


def _batch_image_attachment_id(source, *, owner_user_id: str) -> str | None:
    """Return one same-batch student Image ID; browser bytes/URLs never enter jobs."""
    batch_id = getattr(source, "message_batch_id", None)
    source_channel = getattr(source, "channel_id", None)
    source_id = getattr(source, "name", None)
    if not isinstance(batch_id, str) or not batch_id or not isinstance(source_channel, str) or not isinstance(source_id, str):
        return None
    rows = frappe.get_all(
        "Raven Message",
        filters={"channel_id": source_channel, "owner": owner_user_id, "message_batch_id": batch_id, "is_bot_message": 0, "message_type": "Image"},
        fields=["name"],
        limit_page_length=2,
    )
    image_ids = [row.get("name") for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)]
    if not image_ids:
        return None
    if len(image_ids) != 1:
        raise frappe.ValidationError("exactly one verified Raven image may accompany a question")
    return image_ids[0]


def _send_once_as_student_bot(*, channel_id: str, bot, reply_id: str, reply: str) -> str:
    """Persist one deterministic reply while tolerating Raven's safe HTML normalization."""

    expected = {
        "channel_id": channel_id,
        "is_bot_message": 1,
        "bot": bot.raven_user,
        "text": _safe_raven_html(reply),
        "message_batch_id": reply_id,
    }
    fields = list(expected)
    existing = frappe.db.get_value("Raven Message", reply_id, fields)
    if existing:
        _assert_same_reply(existing, expected)
        return reply_id
    message = frappe.get_doc({"doctype": "Raven Message", "name": reply_id, **expected, "message_type": "Text"})
    try:
        message.insert(ignore_permissions=True, set_name=reply_id)
    except frappe.DuplicateEntryError:
        existing = frappe.db.get_value("Raven Message", reply_id, fields)
        if not existing:
            raise
        _assert_same_reply(existing, expected)
    return reply_id


def _assert_same_reply(existing, expected: dict) -> None:
    actual = dict(zip(expected, existing, strict=True))
    for field in ("channel_id", "is_bot_message", "bot", "message_batch_id"):
        if actual[field] != expected[field]:
            raise frappe.ValidationError("deterministic Raven reply ID conflicts with different message data")
    expected_text = _canonical_bridge_reply_text(expected["text"])
    actual_text = _canonical_bridge_reply_text(actual["text"])
    if expected_text is None or actual_text is None or actual_text != expected_text:
        raise frappe.ValidationError("deterministic Raven reply ID conflicts with different message data")


def _canonical_bridge_reply_text(raw) -> str | None:
    """Compare only the bridge-owned, normalized plain-text reply representation."""

    if not isinstance(raw, str) or not raw.startswith("<p>") or not raw.endswith("</p>"):
        return None
    body = re.sub(r"<br\s*/?>", "\n", raw[3:-4])
    if "<" in body or ">" in body:
        return None
    return unescape(body)


def _feature_enabled() -> bool:
    # A malformed switch disables native hooks; installation/preflight reports
    # the configuration error without breaking the university's message save.
    try:
        return pilot_scope.config_bool("raven_chat_bridge_enabled")
    except frappe.ValidationError:
        return False


def _queue_name() -> str:
    value = frappe.conf.get("raven_chat_bridge_queue", "ai_chat")
    if not isinstance(value, str) or value != "ai_chat":
        raise frappe.ValidationError("raven_chat_bridge_queue must be ai_chat")
    return value


def _text(doc) -> str:
    value = doc.get("text") if isinstance(doc, dict) else getattr(doc, "text", None)
    if not isinstance(value, str):
        return ""
    # Raven stores Text as HTML. Preserve meaningful spaces/newlines, while
    # normalizing only equivalent transport formatting that a browser edit can
    # introduce without changing the student's question.
    return frappe.utils.strip_html_tags(value).replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n").strip()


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
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        raise frappe.PermissionError("An authenticated student session is required")
    if _authorized_thread_bot(user, channel_id) is None:
        raise frappe.PermissionError("Raven thread is not this student's assistant")
    return user


def _canonical_chat_locator(channel_id: str) -> str:
    """Mirror the API's stable Raven channel UUID5 derivation exactly."""
    if not isinstance(channel_id, str) or not channel_id.strip() or len(channel_id) > 255:
        raise frappe.ValidationError("Raven channel is invalid")
    return str(
        uuid5(
            _RAVEN_PERSISTENCE_NAMESPACE,
            json.dumps(
                ["raven-chat-v1", _raven_site(), channel_id.strip()],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
    )


def _canonical_chat_json(
    method: str,
    *,
    user: str,
    channel_id: str,
    suffix: str,
    payload: dict | None = None,
    params: dict | None = None,
    timeout: tuple[float, float] | None = None,
) -> dict:
    """Call one canonical chat resource with bridge-derived S2S authority."""
    if not isinstance(suffix, str) or not suffix.startswith("/") and suffix:
        raise frappe.ValidationError("Raven chat route is invalid")
    return _service_json(
        method,
        f"/v1/chats/{_canonical_chat_locator(channel_id)}{suffix}",
        payload,
        params=params,
        purpose=service_purpose("chat-metadata"),
        user=user,
        channel_id=channel_id,
        **({} if timeout is None else {"timeout": timeout}),
    )


class RavenChatServiceRejected(frappe.ValidationError):
    """The chat service answered with a non-2xx status.

    A ``ValidationError`` like every other failure of :func:`_service_json`,
    so existing callers are unchanged; ``status_code`` lets a best-effort
    caller (``lms_entry``) tell an expected refusal from an outage.  The
    message never carries upstream detail.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__("Raven chat service rejected the request")
        self.status_code = status_code


def _service_json(
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    params: dict | None = None,
    purpose=None,
    user: str | None = None,
    channel_id: str | None = None,
    timeout: tuple[float, float] | None = None,
) -> dict:
    """Use the configured server-only S2S route without surfacing upstream detail.

    ``timeout`` (connect, read) overrides the acceptance budget for a call
    made inside a person's own web request that must not hold the worker.
    """
    request = getattr(requests, method, None)
    if not callable(request):
        raise frappe.ValidationError("Raven chat service client is unavailable")
    try:
        if not isinstance(path, str) or not path.startswith("/"):
            raise frappe.ValidationError("Raven chat service route is invalid")
        query = ""
        if params:
            from urllib.parse import urlencode
            query = urlencode(params, doseq=True, safe="")
        url = f"{_service_url()}{path}" + (f"?{query}" if query else "")
        body = json_bytes(payload) if payload is not None else b""
        request_kwargs = {
            "headers": _outbound_headers(
                method=method.upper(), url=url,
                purpose=purpose or service_purpose("jobs"), user=user, channel_id=channel_id, body=body,
            ),
            "timeout": timeout if timeout is not None else (10, _acceptance_timeout()),
            "data": body,
            "verify": bridge_tls_verify(),
            "allow_redirects": False,
        }
        response = request(url, **request_kwargs)
    except requests.RequestException:
        raise frappe.ValidationError("Raven chat service is unavailable") from None
    if not 200 <= response.status_code < 300:
        raise RavenChatServiceRejected(response.status_code)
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


def _require_native_identifier(value: str, label: str) -> str:
    """Validate a Raven Message.name without pretending it is a UUID."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 255
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise frappe.ValidationError(f"{label} is invalid")
    return value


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


def _assert_job_receipt(payload, *, channel_id: str, question_id: str, source_revision: int = 0) -> str:
    if not isinstance(payload, dict):
        raise frappe.ValidationError("Raven chat job acceptance returned an invalid response")
    job_id = payload.get("job_id")
    reply_id = payload.get("reply_message_id")
    status = payload.get("status")
    if (
        not isinstance(job_id, str)
        or job_id != _job_identifier(channel_id, question_id, source_revision)
        or not isinstance(reply_id, str)
        or reply_id != _reply_identifier(channel_id, question_id, source_revision)
        or payload.get("source_revision", 0) != source_revision
        or not isinstance(status, str)
        or not status
    ):
        raise frappe.ValidationError("Raven chat job acceptance returned an invalid response")
    return job_id


def _stable_identifier(kind: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> str:
    source_revision = _valid_source_revision(source_revision)
    if source_revision:
        kind = f"{kind[:-2]}v2" if kind.endswith("v1") else kind
    values = [kind, _raven_site(), channel_id.strip(), question_message_id.strip()]
    if source_revision:
        values.append(source_revision)
    return str(
        uuid5(
            _RAVEN_PERSISTENCE_NAMESPACE,
            json.dumps(
                values,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
    )


def _job_identifier(channel_id: str, question_id: str, source_revision: int = 0) -> str:
    return _stable_identifier("raven-job-v1", channel_id, question_id, source_revision)


def _reply_identifier(channel_id: str, question_id: str, source_revision: int = 0) -> str:
    return _stable_identifier("raven-reply-v1", channel_id, question_id, source_revision)


def _valid_source_revision(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise frappe.ValidationError("Raven source revision is invalid")
    return value


def _raven_site() -> str:
    site = getattr(getattr(frappe, "local", None), "site", None)
    if not isinstance(site, str) or not site.strip():
        raise frappe.ValidationError("Raven bridge site identity is required")
    return site.strip()


def _require_callback_request(
    *,
    purpose=None,
    owner_user_id: str | None = None,
    channel_id: str | None = None,
    require_channel_claim: bool = True,
    allow_pilot_discovery: bool = False,
) -> None:
    """Authenticate one signed API-to-bridge request before any Raven read.

    ``require_channel_claim`` is an explicit opt-out for the one method that
    has no channel (identity resolution).  It defaults to ``True`` so the six
    channel-bound reader methods keep demanding a string channel exactly as
    before: a channel that became ``None`` through a bug in one of them stays
    an authorization failure rather than quietly taking the owner-only path.

    A disabled bridge (``raven_chat_bridge_enabled`` off, including the
    switch-off ``after_migrate`` writes after a provisioning error) refuses
    every signed callback and reader first, so the API can neither write
    replies into Raven nor read a student's Raven data on a schema the bridge
    could not verify.
    """
    if not _feature_enabled():
        raise frappe.PermissionError("Raven bridge is disabled")
    # Cheap exact-owner rejection precedes authentication; all pilot data reads
    # follow signature/replay verification below.
    if pilot_scope.enabled() and owner_user_id != frappe.conf.get("raven_chat_bridge_lms_sync_principal") and owner_user_id != frappe.conf.get("raven_chat_bridge_pilot_user"):
        raise frappe.PermissionError("Raven pilot scope is not authorized")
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
    mode = frappe.conf.get("raven_service_auth_mode")
    if mode == "signed":
        if purpose is None or not isinstance(owner_user_id, str):
            raise frappe.PermissionError("Raven callback is unauthorized")
        if require_channel_claim:
            if not isinstance(channel_id, str):
                raise frappe.PermissionError("Raven callback is unauthorized")
        elif channel_id is not None or not owner_user_id:
            # Owner-only is a property of the endpoint, not of the arguments.
            raise frappe.PermissionError("Raven callback is unauthorized")
        try:
            verify_frappe_request(purpose=purpose, owner_user_id=owner_user_id, channel_id=channel_id)
        except BridgeServiceAuthUnavailable:
            response = getattr(getattr(frappe, "local", None), "response", None)
            if isinstance(response, dict):
                response["http_status_code"] = 503
            raise frappe.ValidationError("Raven callback authentication is temporarily unavailable") from None
        except BridgeServiceAuthError:
            raise frappe.PermissionError("Raven callback is unauthorized") from None
        _require_pilot_callback_scope(owner_user_id, channel_id, allow_discovery=allow_pilot_discovery and not require_channel_claim and purpose == service_purpose("native-read"))
        return
    if mode != "development":
        raise frappe.PermissionError("Raven callback is unauthorized")
    supplied = headers.get("X-Raven-Callback-Token") if headers is not None else None
    expected = frappe.conf.get("raven_chat_callback_token")
    if not isinstance(supplied, str) or not isinstance(expected, str) or len(expected) < 32:
        raise frappe.PermissionError("Raven callback is unauthorized")
    if not hmac.compare_digest(supplied, expected):
        raise frappe.PermissionError("Raven callback is unauthorized")
    _require_pilot_callback_scope(owner_user_id, channel_id, allow_discovery=False)


def _require_pilot_callback_scope(owner, channel, *, allow_discovery=False):
    if channel is not None:
        pilot_scope.require_channel(owner, channel)
    elif owner == frappe.conf.get("raven_chat_bridge_lms_sync_principal"):
        pilot_scope.require_lms()
    else:
        pilot_scope.require_identity(owner, discovery=allow_discovery)


def _outbound_headers(*, method: str, url: str, purpose, user: str | None, channel_id: str | None, body: bytes) -> dict[str, str]:
    """Issue only a purpose-bound bridge-to-API request envelope."""
    pilot_scope.require_channel(user, channel_id)
    mode = frappe.conf.get("raven_service_auth_mode")
    if mode == "signed":
        try:
            return signed_headers(
                method=method, url=url, purpose=purpose, site=_raven_site(), owner_user_id=user,
                channel_id=channel_id, body=body,
            )
        except BridgeServiceAuthError:
            raise frappe.ValidationError("Raven chat service authentication is unavailable") from None
    if mode != "development":
        raise frappe.ValidationError("Raven chat service authentication is required")
    return {"Authorization": f"Bearer {_service_token()}", "Content-Type": "application/json"}


def _required_callback_text(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
        raise frappe.ValidationError(f"Raven callback {name} is invalid")
    return value


def _question_digest(question: str) -> str:
    return sha256(question.encode("utf-8")).hexdigest()


def _mark_handoff_pending(
    question_id: str, question: str, *, channel_id: str, source=None, source_revision: int = 0
) -> None:
    require_message_handoff_custom_fields()
    source_revision = _valid_source_revision(source_revision)
    digest = _question_digest(question)
    existing = frappe.db.get_value("Raven Message", question_id, HANDOFF_QUESTION_DIGEST_FIELD)
    if existing and existing != digest:
        raise frappe.ValidationError("Raven source digest conflicts with its current revision")
    values = {
        HANDOFF_STATE_FIELD: "pending",
        HANDOFF_CHANNEL_FIELD: channel_id,
        HANDOFF_QUESTION_DIGEST_FIELD: digest,
        HANDOFF_SOURCE_REVISION_FIELD: source_revision,
        HANDOFF_ATTEMPTS_FIELD: 0,
        HANDOFF_JOB_ID_FIELD: _job_identifier(channel_id, question_id, source_revision),
        HANDOFF_NEXT_ATTEMPT_FIELD: None,
    }
    if source is not None:
        for field, value in values.items():
            setattr(source, field, value)
    frappe.db.set_value("Raven Message", question_id, values, update_modified=False)


def _document_before_save(doc):
    """Read Raven's transaction-local pre-save document without trusting edit flags."""
    reader = getattr(doc, "get_doc_before_save", None)
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception:
        # A missing previous version is normal for create/update sequencing;
        # never turn it into a speculative assistant request.
        return None


def _claim_edited_revision(*, question_id: str, old_question: str, question: str, channel_id: str, source) -> int | None:
    """Advance one source revision while holding Raven's source row lock.

    The lock covers only local metadata.  Network acceptance is deliberately
    queued after commit.  A second concurrent save observes the new digest and
    returns without a second handoff.
    """
    require_message_handoff_custom_fields()
    old_digest, digest = _question_digest(old_question), _question_digest(question)
    current = frappe.db.get_value(
        "Raven Message",
        question_id,
        [HANDOFF_QUESTION_DIGEST_FIELD, HANDOFF_SOURCE_REVISION_FIELD],
        as_dict=True,
        for_update=True,
    )
    if not current or not isinstance(current.get(HANDOFF_QUESTION_DIGEST_FIELD), str):
        return None
    if not hmac.compare_digest(current[HANDOFF_QUESTION_DIGEST_FIELD], old_digest):
        return None
    previous_revision = current.get(HANDOFF_SOURCE_REVISION_FIELD)
    if not isinstance(previous_revision, int) or isinstance(previous_revision, bool) or previous_revision < 0:
        return None
    revision = previous_revision + 1
    _valid_source_revision(revision)
    values = {
        HANDOFF_STATE_FIELD: "pending",
        HANDOFF_CHANNEL_FIELD: channel_id,
        HANDOFF_QUESTION_DIGEST_FIELD: digest,
        HANDOFF_SOURCE_REVISION_FIELD: revision,
        HANDOFF_JOB_ID_FIELD: _job_identifier(channel_id, question_id, revision),
        HANDOFF_ATTEMPTS_FIELD: 0,
        HANDOFF_NEXT_ATTEMPT_FIELD: None,
    }
    for field, value in values.items():
        setattr(source, field, value)
    frappe.db.set_value("Raven Message", question_id, values, update_modified=False)
    return revision


def _source_revision_is_current(question_id: str, question: str, source_revision: int) -> bool:
    try:
        source = frappe.get_doc("Raven Message", question_id)
    except Exception:
        return False
    if not hmac.compare_digest(_question_digest(_text(source)), _question_digest(question)):
        return False
    current = frappe.db.get_value(
        "Raven Message", question_id, [HANDOFF_QUESTION_DIGEST_FIELD, HANDOFF_SOURCE_REVISION_FIELD], as_dict=True,
    )
    return _marker_matches(current, question, source_revision)


def _marker_matches(current, question: str, source_revision: int) -> bool:
    if not current or not current.get(HANDOFF_QUESTION_DIGEST_FIELD):
        # Revision zero is the pre-revision deployment contract. A callback
        # may arrive after older bridge code accepted a source without its
        # local marker; retain that one compatible path only.
        return source_revision == 0
    return bool(
        current.get(HANDOFF_SOURCE_REVISION_FIELD) == source_revision
        and isinstance(current.get(HANDOFF_QUESTION_DIGEST_FIELD), str)
        and hmac.compare_digest(current[HANDOFF_QUESTION_DIGEST_FIELD], _question_digest(question))
    )


def _stored_source_revision(question_id: str) -> int | None:
    value = frappe.db.get_value("Raven Message", question_id, HANDOFF_SOURCE_REVISION_FIELD)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _increment_handoff_attempts(question_id: str, *, source_revision: int) -> int | None:
    if not _source_revision_is_current(question_id, _text(frappe.get_doc("Raven Message", question_id)), source_revision):
        return None
    raw = frappe.db.get_value("Raven Message", question_id, HANDOFF_ATTEMPTS_FIELD)
    try:
        attempts = int(raw or 0)
    except (TypeError, ValueError):
        attempts = 0
    attempts += 1
    frappe.db.set_value("Raven Message", question_id, HANDOFF_ATTEMPTS_FIELD, attempts, update_modified=False)
    return attempts


def _set_handoff_state(
    question_id: str, state: str, *, job_id: str | None = None, source_revision: int | None = None
) -> None:
    if source_revision is not None:
        current = frappe.db.get_value("Raven Message", question_id, HANDOFF_SOURCE_REVISION_FIELD)
        if current != source_revision:
            return
    values = {HANDOFF_STATE_FIELD: state}
    if job_id is not None:
        values[HANDOFF_JOB_ID_FIELD] = job_id
    frappe.db.set_value("Raven Message", question_id, values, update_modified=False)


def _mark_accepted(question_id: str, job_id: str, *, source_revision: int) -> None:
    """CAS acceptance so a racing delivered callback is never downgraded."""
    frappe.db.sql(
        f"""UPDATE `tabRaven Message`
        SET `{HANDOFF_STATE_FIELD}`=%s, `{HANDOFF_JOB_ID_FIELD}`=%s, `{HANDOFF_NEXT_ATTEMPT_FIELD}`=NULL
        WHERE `name`=%s AND `{HANDOFF_SOURCE_REVISION_FIELD}`=%s
          AND `{HANDOFF_STATE_FIELD}` IN ('pending', 'retryable')""",
        ("accepted", job_id, question_id, source_revision),
    )


def _mark_acceptance_status(question_id: str, attempts: int, status_code: int, *, source_revision: int) -> None:
    if status_code in {400, 401, 403, 404, 409, 422}:
        _set_handoff_state(question_id, "failed", source_revision=source_revision)
        return
    _mark_retryable(question_id, attempts, source_revision=source_revision)


def _mark_retryable(question_id: str, attempts: int, *, source_revision: int) -> None:
    source = frappe.get_doc("Raven Message", question_id)
    if not _source_revision_is_current(question_id, _text(source), source_revision):
        return
    if attempts >= _MAX_HANDOFF_ATTEMPTS:
        _set_handoff_state(question_id, "failed", source_revision=source_revision)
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


def _locked_current_callback_source(*, question_message_id: str, source_revision: int, question_digest: str):
    """Serialize a callback against a student edit before writing any Raven reply."""
    marker = frappe.db.get_value(
        "Raven Message",
        question_message_id,
        [HANDOFF_QUESTION_DIGEST_FIELD, HANDOFF_SOURCE_REVISION_FIELD],
        as_dict=True,
        for_update=True,
    )
    source = _callback_source_or_404(question_message_id)
    question = _text(source)
    if not _marker_matches(marker, question, source_revision) or not hmac.compare_digest(question_digest, _question_digest(question)):
        return None, ""
    return source, question


def _raise_callback_status(status_code: int, message: str) -> None:
    local = getattr(frappe, "local", None)
    response = getattr(local, "response", None)
    if isinstance(response, dict):
        response["http_status_code"] = status_code
    if status_code == 403:
        raise frappe.PermissionError(message)
    raise frappe.ValidationError(message)
