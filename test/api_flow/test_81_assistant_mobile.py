"""WS3: the mobile app's ``eye_college`` contract, through the real app and workers.

api-flow-marker: ws3-assistant-mobile-v1

``RAVEN_INTEGRATION_MODE=rest`` with ``ASSISTANT_MOBILE_API_ENABLED=true``.
The student holds an OAuth token of the ``eye_college_mobile`` client; the
API asks the site who it is (``frappe.auth.get_logged_user``), checks the
``LMS Enrollment``, accepts the question through the same acceptance use case
and queue as Raven, and the unchanged dispatcher answers it from the library
through the fake gateway.  The answer is stored, never posted to Raven: the
app reads it back with ``GET /v1/assistant/turns/{request_id}``.

``FakeFrappeRest`` is the site, ``FakeGateway`` the model; nothing leaves the
process and no paid call is made.
"""
from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import text

from . import _harness as h
from . import _journey as j
from .test_80_raven_rest_inbox import LMS_COURSE, LMS_LESSON, _world

MOBILE_ENV = {
    "ASSISTANT_MOBILE_API_ENABLED": "true",
    "ASSISTANT_SYNC_WAIT_SECONDS": "0",
    "ASSISTANT_SYNC_POLL_SECONDS": "0.05",
}


def _mobile(start_api, api_flow_world, tmp_path, **env) -> j.JourneyContext:
    ctx = _world(start_api, api_flow_world, tmp_path, **{**MOBILE_ENV, **env})
    ctx.ids["mobile_token"] = ctx.api.world.frappe.issue_token(h.STUDENT_A)
    ctx.ids["mobile_course"] = LMS_COURSE
    return ctx


def _jobs(ctx: j.JourneyContext) -> list[dict]:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT id, kind, state, channel_id, question_message_id, raven_reply_message_id "
            "FROM rag_chat_jobs ORDER BY accepted_at, id"
        )).mappings().all()
    return [dict(row) for row in rows]


def _ask(ctx: j.JourneyContext, **overrides) -> tuple[dict, dict]:
    request = j.mobile_body(ctx, **overrides)
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], json_body=request)
    return request, j.mobile_data(response)


def _turn(ctx: j.JourneyContext, request_id: str) -> dict:
    return j.mobile_data(j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{request_id}", token=ctx.ids["mobile_token"]))


def test_token_ask_poll_answered_with_citations_and_raven_untouched(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    frappe = ctx.api.world.frappe
    sends_before = len(frappe.requests("POST", "send_message"))

    # The three operations, in the walk-through order.
    j.mobile_ask(ctx)
    j.mobile_turn(ctx)
    j.mobile_turns(ctx)

    answered = ctx.ids["mobile_answered"]
    assert answered["status"] == "answered" and answered["course"] == LMS_COURSE and answered["lesson"] is None
    assert "المصادر" not in answered["answer"], "the server's sources block is carried by citations[], not the text"
    [citation] = answered["citations"]
    assert citation == {"type": "published_course_lesson", "course": LMS_COURSE, "lesson": LMS_LESSON,
                        "title": "Heart failure guideline", "chapter_number": None, "lesson_number": None,
                        "excerpt": None}
    # The answer came from the library through the gateway: retrieval, then one answer.
    assert ctx.gateway.embedding_inputs and ctx.gateway.rerank_requests
    assert "Diuretics relieve congestion" in json.dumps(ctx.gateway.chat_requests, ensure_ascii=False)

    # One mobile answer job (plus its summary bookkeeping), in a ``mobile:`` channel; never a title.
    jobs = _jobs(ctx)
    answers = [row for row in jobs if row["kind"] == "answer"]
    assert len(answers) == 1 and answers[0]["channel_id"].startswith("mobile:")
    assert answers[0]["state"] == "delivered" and str(answers[0]["id"]) == answered["turn_id"]
    assert not [row for row in jobs if row["kind"] == "title"], "a mobile conversation never pays for a title"
    # Raven was never written to: no placeholder, no reply.
    assert len(frappe.requests("POST", "send_message")) == sends_before
    assert not frappe.requests("PUT", "/Raven Message/")
    # The token was introspected and named once, then served from the cache.
    assert frappe.introspect_calls.count(ctx.ids["mobile_token"]) == 1
    assert frappe.logged_user_calls.count(ctx.ids["mobile_token"]) == 1
    # The Raven reconciler does not see the mobile job.
    report = ctx.api.reconcile_inbox()
    assert (report.open_jobs, report.cancelled) == (0, 0)


def test_the_same_request_id_is_the_same_turn_and_never_a_second_question(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    request, first = _ask(ctx)
    ctx.api.settle()
    chats = len(ctx.gateway.chat_requests)
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], json_body=request)
    again = j.mobile_data(response)
    assert again["turn_id"] == first["turn_id"] and again["status"] == "answered"
    assert len(ctx.gateway.chat_requests) == chats, "a replayed request_id reached the model"
    assert len([row for row in _jobs(ctx) if row["kind"] == "answer"]) == 1
    # The same request_id with another question is refused.
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"],
                                        json_body={**request, "question": "Something else?"}), 417, "ValidationError")
    # Another student's turn is not this student's.
    other = ctx.api.world.frappe.issue_token(h.STUDENT_B)
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{request['request_id']}", token=other),
                     404, "DoesNotExistError")


def test_a_follow_up_reads_the_conversation_from_the_ledger_and_a_lesson_scopes_it(
    db, start_api, api_flow_world, tmp_path
) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    _ask(ctx)
    ctx.api.settle()
    chats = len(ctx.gateway.chat_requests)
    request, _ = _ask(ctx, question="And which drug class reduces mortality?")
    ctx.api.settle()
    data = _turn(ctx, request["request_id"])
    assert data["status"] in {"answered", "no_sources"}
    prompt = json.dumps(ctx.gateway.chat_requests[chats:], ensure_ascii=False)
    assert j.MOBILE_QUESTION in prompt, "the follow-up's prompt lost the earlier turn of the conversation"
    # A lesson narrows the same course's conversation (a new material scope, so
    # the core starts its history afresh, as for a Raven student who changes it).
    lesson_request, _ = _ask(ctx, question="What do loop diuretics do?", lesson=LMS_LESSON)
    ctx.api.settle()
    scoped = _turn(ctx, lesson_request["request_id"])
    assert scoped["status"] in {"answered", "no_sources"} and scoped["lesson"] == LMS_LESSON
    answers = [row for row in _jobs(ctx) if row["kind"] == "answer"]
    assert len(answers) == 3 and len({row["channel_id"] for row in answers}) == 1, "one conversation per student and course"


def test_ask_waits_for_the_answer_when_it_is_ready_in_time(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path, ASSISTANT_SYNC_WAIT_SECONDS="20")
    _, data = _ask(ctx)
    assert data["status"] == "answered" and data["citations"]


def test_the_rate_limit_refuses_new_questions_but_not_replays(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path, ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW="1")
    request, _ = _ask(ctx)
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"],
                                        json_body=j.mobile_body(ctx)), 429, "TooManyRequestsError")
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], json_body=request)
    assert response.status_code == 200


def test_turns_are_paged_with_a_cursor(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    asked = [_ask(ctx, question=f"Question number {index}?")[0]["request_id"] for index in range(3)]
    ctx.api.settle()
    token = ctx.ids["mobile_token"]
    first = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params={"limit": "2"}))
    assert [turn["request_id"] for turn in first["turns"]] == asked[::-1][:2]
    rest = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/turns", token=token,
                                       params={"limit": "2", "before": first["next_before"]}))
    assert [turn["request_id"] for turn in rest["turns"]] == [asked[0]] and rest["next_before"] is None
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", "/v1/assistant/turns", token=token,
                                        params={"before": str(uuid4())}), 417, "ValidationError")
