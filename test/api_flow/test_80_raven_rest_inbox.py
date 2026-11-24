"""WS2: the whole Raven channel in ``RAVEN_INTEGRATION_MODE=rest``, through the real app and workers.

api-flow-marker: ws2-raven-rest-inbox-v1

No bridge and no Raven change: a student writes to the college assistant in
an unpatched Raven, the inbox poller reads the message with the assistant's
API key, hands it to the existing acceptance use case, posts the "⏳" reply,
and the dispatcher -- unchanged apart from the delivery client the
composition root gives it -- retrieves from the library through the fake
model gateway and replaces the "⏳" with the answer and its sources.  The
student's identity, LMS enrolment and Education ``Student`` record come from
the same site with the read-only service account.

``FakeFrappeRest`` is the site; ``FakeGateway`` the model gateway; nothing
leaves the process, and no paid call is made.
"""
from __future__ import annotations

import json

import pytest

from sqlalchemy import text

from scr.shared.bidi import LRI, PDI, RLM
from scr.integrations import assistant_commands as commands
from scr.integrations.frappe_rest.delivery import REPLY_KEY_FIELD, plain_text_to_raven_html
from scr.integrations.frappe_rest.settings import DEFAULT_PLACEHOLDER_TEXT, DEFAULT_SUPERSEDED_TEXT
from scr.stores.library.contracts import LMS_SOURCE_SYSTEM, AcademicNodeInput, LibraryActor, canonical_lms_course_ref
from scr.stores.library.core import LibraryRepository
from scr.stores.library.lms_import import LMS_NODE_DOCTYPES, lms_node_alias

from . import _harness as h
from . import _journey as j

LMS_COURSE = "api-flow-lms-cardiology"
LMS_REF = canonical_lms_course_ref(LMS_COURSE)
LMS_CHAPTER = "api-flow-lms-heart-failure"
LMS_CHAPTER_ALIAS = lms_node_alias("chapter", LMS_CHAPTER)
LMS_LESSON = "api-flow-lms-diuretics"
LMS_LESSON_ALIAS = lms_node_alias("lesson", LMS_LESSON)
QUESTION = "What relieves congestion in heart failure?"


def _seed_lms_course(api) -> None:
    """The canonical LMS course node and one chapter, as the LMS importer writes them (ق-W)."""

    actor = LibraryActor(h.MODERATOR, frozenset({"moderator"}), frozenset())
    with api.app.state.raven_chat_session_factory() as session, session.begin():
        repository = LibraryRepository(session)
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system=LMS_SOURCE_SYSTEM, source_id=LMS_COURSE, local_alias=lms_node_alias("course", LMS_COURSE),
            kind="course", title="Cardiology (LMS)", source_context=LMS_NODE_DOCTYPES["course"],
            course_ref=LMS_REF, lms_course_ref=LMS_REF,
        ))
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system=LMS_SOURCE_SYSTEM, source_id=LMS_CHAPTER, local_alias=LMS_CHAPTER_ALIAS, kind="chapter",
            title="Heart failure", source_context=LMS_NODE_DOCTYPES["chapter"],
            parent_alias=lms_node_alias("course", LMS_COURSE), course_ref=LMS_REF, lms_course_ref=LMS_REF,
        ))
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system=LMS_SOURCE_SYSTEM, source_id=LMS_LESSON, local_alias=LMS_LESSON_ALIAS, kind="lesson",
            title="Diuretics", source_context=LMS_NODE_DOCTYPES["lesson"], parent_alias=LMS_CHAPTER_ALIAS,
            course_ref=LMS_REF, lms_course_ref=LMS_REF,
        ))


def _world(start_api, api_flow_world, tmp_path, **env) -> j.JourneyContext:
    environment = {**h.rest_mode_environment(api_flow_world, tmp_path), **env}
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    frappe.add_user(h.MODERATOR, roles=("Moderator",), student_record=None)
    # What the live LMS lesson ACL reads (``authorize_lms_lessons``, service account).
    frappe.site.put("LMS Course", {"name": LMS_COURSE, "title": "Cardiology", "published": 1})
    frappe.site.put("Course Lesson", {"name": LMS_LESSON, "course": LMS_COURSE, "chapter": LMS_CHAPTER})
    api = start_api("native+library", workers=True, env=environment)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    _seed_lms_course(api)
    accepted = j.ok(j.upload(
        ctx, path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, owner=h.MODERATOR,
        fields={"course_ref": LMS_REF, "chapter_ref": LMS_CHAPTER_ALIAS, "lesson_ref": LMS_LESSON_ALIAS,
                "title": "Heart failure guideline", "idempotency_key": j.key("rest-lms")},
        filename="guideline.txt", content=j.PUBLIC_TEXT.encode(),
    ), 202)
    api.settle()
    path = f"/v1/admin/academic-resources/{accepted['resource_id']}/publication"
    j.ok(j.moderator(ctx, "PATCH", path, json_body={"published": True, "version_id": accepted["version_id"]}))
    ctx.ids["resource"] = accepted["resource_id"]
    api.settle()
    return ctx


def _job_for(ctx: j.JourneyContext, message_id: str) -> dict:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT id, state, answer_reason, failure_kind, raven_reply_message_id, rag_library_selection_json, "
            "source_revision FROM rag_chat_jobs WHERE kind = 'answer' AND question_message_id = :message "
            "ORDER BY accepted_at"
        ), {"message": message_id}).mappings().all()
    return [dict(row) for row in rows]


def _ask(ctx: j.JourneyContext, content: str) -> tuple[str, dict]:
    """The student writes in Raven; one poll accepts it; the workers answer and deliver."""

    frappe = ctx.api.world.frappe
    message = frappe.post(frappe.dm(h.STUDENT_A), h.STUDENT_A, content)
    report = ctx.api.poll_inbox()
    assert report.accepted == 1, (report, content)
    ctx.api.settle()
    [job] = _job_for(ctx, message)
    return message, job


def test_a_student_writes_in_raven_and_gets_a_placeholder_then_the_library_answer(
    db, start_api, api_flow_world, tmp_path
) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    frappe = ctx.api.world.frappe
    chats_before = len(ctx.gateway.chat_requests)

    # Course commands work as before: answered by the dispatcher, no model call.
    listing, job = _ask(ctx, "/مواد")
    assert job["answer_reason"] == "assistant_command" and job["state"] == "delivered"
    [reply] = frappe.replies(listing)
    # Plan P3: the Raven edge isolates the LTR runs of an Arabic reply (default on).
    assert reply["content"].startswith(RLM) and LRI + "Cardiology (LMS)" + PDI in reply["content"]
    assert commands._LIST_HEADER in _unmarked(reply) and "1. Cardiology (LMS)" in _unmarked(reply)
    chosen, job = _ask(ctx, "/مادة 1")
    assert commands._CHOSEN in _unmarked(frappe.replies(chosen)[0])
    assert len(ctx.gateway.chat_requests) == chats_before, "a command reached the model"

    # The question: poll -> accept -> "⏳" -> retrieval -> final edit of the same message.
    question, job = _ask(ctx, QUESTION)
    assert job["state"] == "delivered" and job["answer_reason"] != "assistant_command"
    assert {entry["course_ref"] for entry in json.loads(job["rag_library_selection_json"])["courses"]} == {LMS_REF}
    assert {resource for resource, _ in j._retrieved_resources(ctx, question)} == {ctx.ids["resource"]}
    assert ctx.gateway.embedding_inputs and ctx.gateway.rerank_requests, "retrieval never reached the gateway"
    prompt = json.dumps(ctx.gateway.chat_requests[chats_before:], ensure_ascii=False)
    assert "Diuretics relieve congestion" in prompt
    [reply] = frappe.replies(question)
    assert json.loads(reply["json"]) == {REPLY_KEY_FIELD: _reply_key(ctx, question)}
    assert reply["is_reply"] == 1 and reply["owner"] == frappe.assistant
    # The poller posted the placeholder; delivery edited that same message.
    posts = [r for r in frappe.requests("POST", "send_message") if json.loads(r.content)["linked_message"] == question]
    edits = frappe.requests("PUT", f"/Raven Message/{reply['name']}")
    assert len(posts) == 1 and json.loads(posts[0].content)["text"] == plain_text_to_raven_html(DEFAULT_PLACEHOLDER_TEXT)
    assert len(edits) == 1 and frappe.site.requests.index(posts[0]) < frappe.site.requests.index(edits[0])
    assert reply["text"] != plain_text_to_raven_html(DEFAULT_PLACEHOLDER_TEXT)
    assert "المصادر" in _unmarked(reply) and "Heart failure guideline" in _unmarked(reply).split("المصادر")[-1], (
        "the answer lost its cited sources line"
    )
    assert job["raven_reply_message_id"] == reply["name"], "the receipt records Raven's own reply name"

    # Identity came from the site, with the service account: User, LMS Enrollment, Student.
    service = frappe.service_key.authorization()
    for doctype in ("User", "LMS Enrollment", "Student"):
        reads = frappe.requests("GET", f"/api/resource/{doctype}")
        assert reads and all(r.headers["authorization"] == service for r in reads), doctype

    # Nothing new: a poll accepts nothing and posts nothing.
    sent = frappe.site.sent
    assert ctx.api.poll_inbox().accepted == 0 and frappe.site.sent == sent
    # The reconciler finds nothing open and changes nothing.
    report = ctx.api.reconcile_inbox()
    assert (report.open_jobs, report.cancelled, report.unavailable) == (0, 0, False) and frappe.site.sent == sent


def _unmarked(reply: dict) -> str:
    """A delivered reply without the bidi marks the presentation edge adds."""
    return reply["content"].replace(LRI, "").replace(PDI, "").replace(RLM, "")


def _reply_key(ctx: j.JourneyContext, question: str) -> str:
    from scr.integrations.raven_job_contract import deterministic_reply_id

    frappe = ctx.api.world.frappe
    [job] = _job_for(ctx, question)
    return str(deterministic_reply_id(h.SITE, frappe.dm(h.STUDENT_A), question, job["source_revision"]))


def test_an_edited_question_is_answered_again_and_a_deleted_one_is_cancelled(
    db, start_api, api_flow_world, tmp_path
) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    frappe = ctx.api.world.frappe
    question, first = _ask(ctx, QUESTION)
    assert first["state"] == "delivered" and first["source_revision"] == 0

    # An edit is a new revision: a second job and a second reply; the first stays.
    frappe.edit(question, "What relieves breathlessness in heart failure?")
    assert ctx.api.poll_inbox().accepted == 1
    ctx.api.settle()
    jobs = _job_for(ctx, question)
    assert [row["source_revision"] for row in jobs][0] == 0 and jobs[-1]["source_revision"] > 0
    assert jobs[-1]["state"] == "delivered" and len(frappe.replies(question)) == 2

    # A question deleted before any worker claims it: the reconciler cancels it.
    ctx.api.stop_workers()
    channel = frappe.dm(h.STUDENT_A)
    doomed = frappe.post(channel, h.STUDENT_A, "Explain diuretic resistance.")
    assert ctx.api.poll_inbox().accepted == 1
    [placeholder] = frappe.replies(doomed)
    assert placeholder["text"] == plain_text_to_raven_html(DEFAULT_PLACEHOLDER_TEXT)
    frappe.delete(doomed)
    with ctx.api.app.state.raven_chat_session_factory() as session, session.begin():
        # Past the reconciler's grace period.
        session.execute(text("UPDATE rag_chat_jobs SET accepted_at = accepted_at - INTERVAL 10 MINUTE "
                             "WHERE question_message_id = :message"), {"message": doomed})
    report = ctx.api.reconcile_inbox()
    assert report.cancelled == 1
    [job] = _job_for(ctx, doomed)
    assert (job["state"], job["failure_kind"]) == ("failed", "cancelled")
    # Its "⏳" does not stay: the same pass replaced it with the fixed notice.
    assert report.superseded == 1
    assert frappe.replies(doomed)[0]["text"] == plain_text_to_raven_html(DEFAULT_SUPERSEDED_TEXT)

    # A question whose text changed under a pending answer: the answer is never
    # delivered to it, and its "⏳" gets the fixed notice too (at generation or
    # delivery, whichever sees the change first, then by the reconciler).
    stale = frappe.post(channel, h.STUDENT_A, "What do ACE inhibitors do?")
    assert ctx.api.poll_inbox().accepted == 1
    row = frappe.site.documents["Raven Message"][stale]
    row.update(content="changed without Raven's edit flag", text="<p>changed</p>")
    ctx.api.start_workers()
    ctx.api.settle()
    [job] = _job_for(ctx, stale)
    assert job["state"] == "failed" and job["failure_kind"] in {"stale_source", "native_source_stale"}
    ctx.api.reconcile_inbox()
    [reply] = frappe.replies(stale)
    assert reply["text"] == plain_text_to_raven_html(DEFAULT_SUPERSEDED_TEXT)


def test_a_frappe_outage_backs_the_inbox_off_without_losing_a_question(db, start_api, api_flow_world, tmp_path) -> None:
    from scr.integrations.frappe_rest.inbox import InboxUnavailable

    ctx = _world(start_api, api_flow_world, tmp_path, FRAPPE_REST_CIRCUIT_FAILURE_THRESHOLD="100")
    frappe = ctx.api.world.frappe
    message = frappe.post(frappe.dm(h.STUDENT_A), h.STUDENT_A, QUESTION)
    frappe.site.failures.extend([503] * 3)
    try:
        ctx.api.poll_inbox()
    except InboxUnavailable:
        pass
    else:  # pragma: no cover - the outage must surface
        raise AssertionError("an outage did not back the inbox off")
    assert _job_for(ctx, message) == []
    assert ctx.api.poll_inbox().accepted == 1
    ctx.api.settle()
    assert _job_for(ctx, message)[0]["state"] == "delivered"


def test_a_manual_upload_into_an_lms_course_must_name_one_of_its_chapters_lessons(
    db, start_api, api_flow_world, tmp_path
) -> None:
    """2026-11-01: without a lesson the file would be indexed but never searched (the live lesson check)."""

    ctx = _world(start_api, api_flow_world, tmp_path)
    with ctx.api.app.state.raven_chat_session_factory() as session:
        stored = session.execute(text("SELECT lesson_ref, lms_source_key FROM rag_library_resources WHERE id = :id"),
                                 {"id": ctx.ids["resource"]}).one()
    assert tuple(stored) == (LMS_LESSON_ALIAS, None), "the route stores the lesson; the sync's key stays empty"

    def upload(**placement: str) -> dict:
        fields = {"course_ref": LMS_REF, "chapter_ref": LMS_CHAPTER_ALIAS, "title": "Another guideline",
                  "idempotency_key": j.key("lesson-rule"), **placement}
        return j.upload(ctx, path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, owner=h.MODERATOR,
                        fields=fields, filename="other.txt", content=j.PUBLIC_TEXT.encode())

    assert upload().status_code == 400, "an LMS course upload without a lesson"
    assert upload(lesson_ref=lms_node_alias("lesson", "no-such-lesson")).status_code == 409
    assert upload(lesson_ref=LMS_LESSON_ALIAS).status_code == 202


def _summary_jobs(ctx: j.JourneyContext) -> int:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        return session.execute(text("SELECT COUNT(*) FROM rag_chat_jobs WHERE kind = 'summary'")).scalar_one()


@pytest.mark.parametrize(("precheck", "summaries"), [("true", 0), ("false", 1)])
def test_a_short_conversation_queues_no_summary_when_the_answer_proves_none_is_due(
    db, start_api, api_flow_world, tmp_path, precheck, summaries,
) -> None:
    """Plan 2026-11-23, E25: the answer's over-estimate decides; off keeps the summary job."""
    ctx = _world(start_api, api_flow_world, tmp_path, RAVEN_SUMMARY_PRECHECK_ENABLED=precheck)
    _ask(ctx, "/مادة 1")
    before = _summary_jobs(ctx)
    question, job = _ask(ctx, QUESTION)
    assert job["state"] == "delivered"
    assert _summary_jobs(ctx) - before == summaries
