"""W6 (2026-11-05): Raven threads are conversations, and a student's file goes into their library.

api-flow-marker: w6-raven-threads-and-files-v1

Through the real app, the real library worker and the production inbox wiring
(``build_raven_inbox``), against ``FakeFrappeRest`` and the fake model gateway:

* a PDF/DOCX/PPTX/TXT the student sends in the assistant's DM is downloaded
  once, staged into the student's private library in the DM's chosen course
  (``library_api.StudentFiles``, the mobile upload's path), indexed by the
  worker, and its "📄" reply turns into "✅"; the next question searches it;
* a thread the student opens in that DM is its own conversation: it inherits
  the DM's course on its first question, its answers go inside the thread, and
  a command in the thread leaves the DM's choice alone.

Nothing leaves the process; no paid call is made.
"""
from __future__ import annotations

import json
import time

from sqlalchemy import text

from scr.integrations.frappe_rest.inbox import FILE_NOTICES, file_idempotency_key

from . import _harness as h
from . import _journey as j
from .test_80_raven_rest_inbox import LMS_REF, QUESTION, _ask, _job_for, _world

PRIVATE_NOTE = (
    "Private study note. Torsemide is the loop diuretic I should remember for congestion; "
    "the private marker for this note is ZEBRA-41."
)
#: Polls are cheap; one second between status checks keeps the journey short.
_FAST_FILE_CHECKS = {"RAVEN_INBOX_FILE_STATUS_POLL_SECONDS": "1"}


def _choose_the_course(ctx: j.JourneyContext) -> None:
    _ask(ctx, "/مواد")
    _ask(ctx, "/مادة 1")


def _replies_in(ctx: j.JourneyContext, message: str) -> list[dict]:
    return ctx.api.world.frappe.replies(message)


def _private_resources(ctx: j.JourneyContext) -> list[dict]:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT id, owner_user_id, course_ref, idempotency_key FROM rag_library_resources WHERE scope = 'private'"
        )).mappings().all()
    return [dict(row) for row in rows]


def _downloads(ctx: j.JourneyContext, file_url: str) -> int:
    return len(ctx.api.world.frappe.requests("GET", file_url))


def test_a_file_sent_in_the_dm_goes_into_the_students_library_once_and_is_searched(
    db, start_api, api_flow_world, tmp_path
) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path, **_FAST_FILE_CHECKS)
    frappe = ctx.api.world.frappe
    channel = frappe.dm(h.STUDENT_A)

    # Before a course is chosen: a fixed notice, nothing downloaded.
    early_url = "/private/files/early-notes.txt"
    early = frappe.post_file(channel, h.STUDENT_A, early_url, PRIVATE_NOTE.encode())
    ctx.api.poll_inbox()
    [notice] = _replies_in(ctx, early)
    assert notice["content"] == FILE_NOTICES["no_course"] and _downloads(ctx, early_url) == 0

    # An unsupported type: a fixed notice too.
    other = frappe.post_file(channel, h.STUDENT_A, "/private/files/song.mp3", b"ID3")
    ctx.api.poll_inbox()
    assert _replies_in(ctx, other)[0]["content"] == FILE_NOTICES["unsupported_file"]

    _choose_the_course(ctx)
    file_url = "/private/files/torsemide-notes.txt"
    sent = frappe.post_file(channel, h.STUDENT_A, file_url, PRIVATE_NOTE.encode())
    report = ctx.api.poll_inbox()
    assert report.files_staged == 1
    [reply] = _replies_in(ctx, sent)
    assert reply["content"] == FILE_NOTICES["received"] and reply["channel_id"] == channel
    [resource] = _private_resources(ctx)
    assert (resource["owner_user_id"], resource["course_ref"], resource["idempotency_key"]) == (
        h.STUDENT_A, LMS_REF, file_idempotency_key(sent))

    # The worker indexes it; the next due status check edits the same reply.
    ctx.api.settle()
    time.sleep(1.1)
    report = ctx.api.poll_inbox()
    assert report.files_finished == 1
    [reply] = _replies_in(ctx, sent)
    assert reply["content"] == FILE_NOTICES["ready"]
    edits = frappe.requests("PUT", f"/Raven Message/{reply['name']}")
    assert len(edits) == 2, "one edit to '📄', one to '✅'"

    # A rescan (the reconciler) neither downloads nor stages it again.
    ctx.api.reconcile_inbox()
    ctx.api.poll_inbox()
    assert _downloads(ctx, file_url) == 1 and len(_private_resources(ctx)) == 1
    assert len(_replies_in(ctx, sent)) == 1

    # A whole-course question now searches the student's own file.
    question, job = _ask(ctx, "Which loop diuretic is in my private note?")
    assert job["state"] == "delivered"
    scopes = {scope for _, scope in j._retrieved_resources(ctx, question)}
    assert "private" in scopes, "the student's own file was not searched"


def test_a_thread_of_the_dm_is_its_own_conversation_and_inherits_the_dms_course(
    db, start_api, api_flow_world, tmp_path
) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    frappe = ctx.api.world.frappe
    channel = frappe.dm(h.STUDENT_A)
    _choose_the_course(ctx)
    root, first = _ask(ctx, QUESTION)
    assert first["state"] == "delivered"

    # The student opens a thread on their question and asks inside it.
    thread = frappe.thread(root)
    asked = frappe.post(thread, h.STUDENT_A, "And what about diuretic resistance?")
    assert ctx.api.poll_inbox().accepted == 1
    ctx.api.settle()
    [job] = _job_for(ctx, asked)
    assert job["state"] == "delivered"
    assert {entry["course_ref"] for entry in json.loads(job["rag_library_selection_json"])["courses"]} == {LMS_REF}, (
        "the thread did not inherit the DM's course"
    )
    [reply] = frappe.replies(asked)
    assert reply["channel_id"] == thread, "the answer went outside the thread"
    with ctx.api.app.state.raven_chat_session_factory() as session:
        channels = set(session.execute(text(
            "SELECT DISTINCT channel_id FROM rag_chat_jobs WHERE kind = 'answer'"
        )).scalars())
    assert {channel, thread} <= channels, "the thread is a conversation of its own"

    # Cancelling the course inside the thread leaves the DM's choice alone.
    _cancel = frappe.post(thread, h.STUDENT_A, "/الغاء")
    assert ctx.api.poll_inbox().accepted == 1
    ctx.api.settle()
    again, job = _ask(ctx, "What relieves congestion again?")
    assert {entry["course_ref"] for entry in json.loads(job["rag_library_selection_json"])["courses"]} == {LMS_REF}

    # A thread someone else joined is not the student's conversation.
    foreign = frappe.thread(again, members=(h.STUDENT_A, frappe.assistant, h.MODERATOR))
    stranger = frappe.post(foreign, h.STUDENT_A, "Is this thread private?")
    report = ctx.api.poll_inbox()
    assert report.accepted == 0 and report.reasons.get("not_a_student_dm") == 1
    assert _job_for(ctx, stranger) == []


def test_a_file_sent_inside_a_thread_goes_to_the_threads_course(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path, **_FAST_FILE_CHECKS)
    frappe = ctx.api.world.frappe
    _choose_the_course(ctx)
    root, _ = _ask(ctx, QUESTION)
    thread = frappe.thread(root)
    sent = frappe.post_file(thread, h.STUDENT_A, "/private/files/thread-notes.txt", PRIVATE_NOTE.encode())
    ctx.api.poll_inbox()
    [reply] = _replies_in(ctx, sent)
    assert reply["channel_id"] == thread and reply["content"] == FILE_NOTICES["received"]
    [resource] = _private_resources(ctx)
    assert resource["course_ref"] == LMS_REF
