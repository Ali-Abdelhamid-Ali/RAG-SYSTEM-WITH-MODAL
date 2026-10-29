"""Runs inside the isolated Frappe bench container; sent as ``python -c <source>``.

Three commands, each reading one JSON object on stdin and printing one JSON
object on stdout:

* ``check``  -> ``{"student_ok", "parent_channel_ok", "selection_courses"}``
* ``ask``    -> ``{"sent_at_utc", "client_id", "source_message_id"}``: the
  question is sent exactly as the patched Raven composer sends it
  (``prepare_library_selection`` then ``send_message_with_attachments`` with
  the selection token), as the synthetic student.  The question text arrives
  on stdin only -- never in argv, which ``ps`` and Docker events can show.
* ``status`` -> handoff state, job id, thread and, per bot reply in the
  thread, sizes and ``[S#]`` counts.  The reply text is read here and never
  leaves this process: only counts and a versioned digest/UTF-8 length are printed.

This file must stay standard-library only at module level: the bench image has
no ``scr`` package.  ``frappe`` and the Raven/bridge entry points are resolved
inside ``main`` (``frappe.get_attr``), which is also what lets a test inject a
fake ``frappe``.
"""

from __future__ import annotations

import hashlib
from html import unescape
import json
import re
import sys
import uuid
from datetime import datetime, timezone

SITES_PATH = "/home/frappe/frappe-bench/sites"
PREPARE = "raven_chat_bridge.library_selection.prepare_library_selection"
SEND = "raven.api.raven_message.send_message_with_attachments"
SELECTION_FIELD = "rag_library_chat_selection_json"
HANDOFF_CHANNEL_FIELD = "rag_chat_handoff_channel_id"
MAX_STDIN_BYTES = 64 * 1024
MAX_BOT_REPLIES = 64
REPLY_TEXT_CONTRACT = "raven-bridge-reply-text/1"
_CITE = re.compile(r"\[S(\d{1,3})\]")
_IDENTIFIER = re.compile(r"\A[A-Za-z0-9._@:-]{1,140}\Z")
COMMANDS = ("check", "ask", "status")


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _utc(value: object) -> str | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return None


def _courses(frappe, channel_id: str) -> list | None:
    raw = frappe.db.get_value("Raven Channel", channel_id, SELECTION_FIELD)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        saved = json.loads(raw)
    except ValueError:
        return None
    courses = saved.get("courses") if isinstance(saved, dict) else None
    return courses if isinstance(courses, list) else None


def _canonical_bridge_reply_text(raw) -> str | None:
    """Pure copy of bridge/events.py's decoder; pinned by equivalence tests.

    Importing the bridge would import Frappe. Keep this standalone probe
    stdlib-only, and change the contract version if the decoder changes.
    """

    if not isinstance(raw, str) or not raw.startswith("<p>") or not raw.endswith("</p>"):
        return None
    body = re.sub(r"<br\s*/?>", "\n", raw[3:-4])
    if "<" in body or ">" in body:
        return None
    return unescape(body)


def reply_text_fingerprint(raw: object, reply_id: object) -> dict:
    """Text-free readback evidence, not a verdict that a trace was delivered.

    The digest is unsalted and only suitable for this synthetic rehearsal.
    Unsupported HTML/UTF-8 or a missing message ID is unverified, never a
    digest of a fallback tag-stripper or silently normalized text.
    """

    result = {
        "reply_text_contract": REPLY_TEXT_CONTRACT,
        "reply_text_complete": False,
        "reply_text_sha256": None,
        "reply_text_utf8_bytes": None,
    }
    plain = _canonical_bridge_reply_text(raw)
    if plain is None or _identifier(reply_id) is None:
        return result
    try:
        encoded = plain.encode("utf-8")
    except UnicodeError:
        return result
    result.update(reply_text_complete=True, reply_text_sha256=hashlib.sha256(encoded).hexdigest(),
                  reply_text_utf8_bytes=len(encoded))
    return result


def reply_counts(frappe, row) -> dict:
    """Sizes and citation-marker counts of one bot reply; the text stays here."""

    plain = frappe.utils.strip_html_tags(row.get("text") or "")
    labels = [int(match) for match in _CITE.findall(plain)]
    return {
        "name": _identifier(row.get("name")),
        "creation_utc": _utc(row.get("creation")),
        "chars": len(plain),
        "arabic_letters": sum(1 for character in plain if "؀" <= character <= "ۿ" and character.isalpha()),
        "latin_letters": sum(1 for character in plain if character.isascii() and character.isalpha()),
        "cite_markers_total": len(labels),
        "cite_labels": sorted(set(labels)),
        **reply_text_fingerprint(row.get("text"), row.get("name")),
    }


def _check(frappe, request: dict) -> dict:
    owner = request["owner_user_id"]
    parent = request["parent_channel_id"]
    student_ok = bool(frappe.db.exists("User", owner)) and frappe.db.get_value("User", owner, "enabled") == 1
    parent_ok = bool(frappe.db.exists("Raven Channel", parent))
    courses = _courses(frappe, parent) if parent_ok else None
    return {
        "student_ok": bool(student_ok),
        "parent_channel_ok": bool(parent_ok and courses is not None),
        "selection_courses": len(courses) if courses is not None else 0,
    }


def _ask(frappe, request: dict) -> dict:
    question = request["question"]
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question")
    frappe.set_user(request["owner_user_id"])
    courses = _courses(frappe, request["selection_channel_id"])
    if courses is None:
        raise ValueError("selection")
    prepare = frappe.get_attr(PREPARE)
    send = frappe.get_attr(SEND)
    client_id = str(uuid.uuid4())
    prepared = prepare(channel_id=request["channel_id"], client_id=client_id, courses=json.dumps(courses))
    frappe.db.commit()
    sent_at = datetime.now(timezone.utc)
    messages = send(
        channel_id=request["channel_id"],
        content=f"<p>{frappe.utils.escape_html(question)}</p>",
        files=[],
        client_id=client_id,
        library_selection_token=prepared["selection_token"],
    )
    frappe.db.commit()
    names = [item.get("name") if isinstance(item, dict) else getattr(item, "name", None) for item in (messages or [])]
    source = _identifier(names[0]) if names else None
    if source is None:
        raise ValueError("source")
    return {"sent_at_utc": _utc(sent_at), "client_id": client_id, "source_message_id": source}


def _thread(frappe, source: str, message) -> str | None:
    handoff = _identifier(message.get(HANDOFF_CHANNEL_FIELD))
    if handoff is not None:
        return handoff
    rooted = frappe.db.get_value("Raven Channel", {"channel_name": source, "is_ai_thread": 1}, "name")
    if _identifier(rooted) is not None:
        return rooted
    channel = _identifier(message.get("channel_id"))
    if channel is not None and frappe.db.get_value("Raven Channel", channel, "is_ai_thread") == 1:
        return channel
    return None


def _status(frappe, request: dict) -> dict:
    source = request["source_message_id"]
    message = frappe.db.get_value(
        "Raven Message",
        source,
        ["channel_id", "rag_chat_handoff_state", "rag_chat_job_id", HANDOFF_CHANNEL_FIELD, "rag_chat_handoff_attempts"],
        as_dict=True,
    )
    if not message:
        raise ValueError("source")
    thread = _thread(frappe, source, message)
    replies = []
    if thread is not None:
        rows = frappe.db.sql(
            "select name, creation, text from `tabRaven Message` "
            "where channel_id=%s and is_bot_message=1 order by creation limit %s",
            (thread, MAX_BOT_REPLIES),
            as_dict=True,
        )
        replies = [reply_counts(frappe, row) for row in rows]
    attempts = message.get("rag_chat_handoff_attempts")
    return {
        "handoff_state": _identifier(message.get("rag_chat_handoff_state")),
        "job_id": _identifier(message.get("rag_chat_job_id")),
        "attempts": attempts if type(attempts) is int else None,
        "thread": thread,
        "bot_replies": replies,
    }


_HANDLERS = {"check": _check, "ask": _ask, "status": _status}


def main(argv=None, *, frappe=None, stdin=None, stdout=None) -> int:
    """Run one command.  Exit 0 with one JSON line, 2 on bad usage, 1 on failure.

    A failure prints only the exception *type* name: Frappe messages can
    quote document content.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    if len(args) != 1 or args[0] not in COMMANDS:
        print(json.dumps({"ok": False, "code": "usage"}), file=stdout)
        return 2
    try:
        raw = stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            raise ValueError("stdin")
        request = json.loads(raw)
        if not isinstance(request, dict) or request.get("site") != "raven.localhost":
            raise ValueError("site")
    except ValueError:
        print(json.dumps({"ok": False, "code": "bad_request"}), file=stdout)
        return 2
    if frappe is None:
        import frappe  # noqa: PLC0415 - only inside the bench container

    frappe.init(site=request["site"], sites_path=SITES_PATH)
    frappe.connect()
    try:
        result = _HANDLERS[args[0]](frappe, request)
    except Exception as error:  # noqa: BLE001 - reported by type name only
        print(json.dumps({"ok": False, "code": "failed", "error_type": type(error).__name__}), file=stdout)
        return 1
    finally:
        frappe.destroy()
    print(json.dumps(result, separators=(",", ":")), file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
