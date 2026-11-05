"""Channel parity (2026-11-05): one question limit, the conversation list, the waking-model notice.

api-flow-marker: parity-r5-m1-b3-v1

Through the real app, the real workers and the production inbox wiring
(``build_raven_inbox``), against ``FakeFrappeRest`` and the fake gateway:

* **R5** -- a student's questions are counted across Raven and the mobile
  app together; at the limit Raven answers with the limit's fixed notice and
  no job, the mobile API with 429; course commands are never counted;
* **M1** -- ``GET /v1/assistant/conversations`` lists the student's
  conversations of one course (the default one too), newest activity first,
  paged with ``before`` / ``next_before``;
* **B3** -- while the GPU wakes (the gateway's readiness says ``starting``)
  the Raven "⏳" becomes the waking notice and the mobile turn says the same;
  once the model serves, both get the answer.

Nothing leaves the process; no paid call is made.
"""
from __future__ import annotations

import time
from uuid import uuid4

from sqlalchemy import text

from scr.integrations.assistant_mobile.contract import MODEL_WAKING_MESSAGE, STATUS_MESSAGES
from scr.integrations.frappe_rest.settings import DEFAULT_COLD_START_TEXT, DEFAULT_PLACEHOLDER_TEXT
from scr.shared.question_rate_limit import QuestionRateLimitSettings

from . import _harness as h
from . import _journey as j
from .test_80_raven_rest_inbox import LMS_COURSE, QUESTION, _ask as _raven_ask, _job_for
from .test_81_assistant_mobile import _ask as _mobile_ask, _mobile


def _answer_jobs(ctx: j.JourneyContext) -> list[dict]:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT question_message_id, state, failure_kind, answer_reason FROM rag_chat_jobs "
            "WHERE kind = 'answer' ORDER BY accepted_at, id"
        )).mappings().all()
    return [dict(row) for row in rows]


# -- R5 ------------------------------------------------------------------------


def test_one_question_limit_counts_raven_and_mobile_together(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path, RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW="2")
    frappe = ctx.api.world.frappe
    token = ctx.ids["mobile_token"]

    # Course commands are not questions: never counted.
    _raven_ask(ctx, "/مواد")
    _raven_ask(ctx, "/مادة 1")
    _raven_ask(ctx, QUESTION)            # question 1 (Raven)
    _mobile_ask(ctx)                     # question 2 (mobile)
    ctx.api.settle()

    # Raven: the third question is refused with the limit's notice and leaves no job.
    third = frappe.post(frappe.dm(h.STUDENT_A), h.STUDENT_A, "And what about potassium?")
    report = ctx.api.poll_inbox()
    assert (report.accepted, report.notices, report.reasons.get("rate_limited")) == (0, 1, 1), report
    [notice] = frappe.replies(third)
    assert notice["content"] == QuestionRateLimitSettings(2, 300).notice()
    assert notice["content"] == "وصلت لحد الأسئلة: 2 أسئلة كل 5 دقايق. استنى شوية وابعت تاني."
    assert _job_for(ctx, third) == []
    # Polling again does not refuse it twice (the revision was handled).
    assert ctx.api.poll_inbox().notices == 0 and len(frappe.replies(third)) == 1

    # Mobile: the same student is at the limit there too.
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token,
                                        json_body=j.mobile_body(ctx)), 429, "TooManyRequestsError")

    # A command still works at the limit.
    _raven_ask(ctx, "/مواد")
    jobs = _answer_jobs(ctx)
    assert sum(1 for row in jobs if row["answer_reason"] not in ("assistant_command", "assistant_command_image")) == 2


# -- M1 ------------------------------------------------------------------------


def test_the_conversation_list_shows_each_conversation_of_the_course(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    token = ctx.ids["mobile_token"]
    first, second = str(uuid4()), str(uuid4())
    _mobile_ask(ctx, question="What relieves congestion?")
    _mobile_ask(ctx, conversation_id=first, question="Which diuretic is first line?")
    _mobile_ask(ctx, conversation_id=second, question="What is cardiac output?")
    _mobile_ask(ctx, conversation_id=first, question="And its dose?")
    ctx.api.settle()

    def listed(**params) -> dict:
        return j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/conversations", token=token,
                                           params={"course": LMS_COURSE, **params}))

    data = listed()
    assert [(item["conversation_id"], item["first_question"], item["turn_count"]) for item in data["conversations"]] == [
        (first, "Which diuretic is first line?", 2),
        (second, "What is cardiac output?", 1),
        (None, "What relieves congestion?", 1),
    ]
    assert all(item["last_activity_at"] for item in data["conversations"])
    # Paging: the cursor of a conversation, then ``default`` for the default one.
    page = listed(limit="2")
    assert [item["conversation_id"] for item in page["conversations"]] == [first, second]
    assert page["next_before"] == second
    rest = listed(limit="2", before=second)
    assert [item["conversation_id"] for item in rest["conversations"]] == [None] and rest["next_before"] is None
    # Each conversation's turns are the ones the list counts.
    turns = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/turns", token=token,
                                        params={"course": LMS_COURSE, "conversation_id": first}))
    assert len(turns["turns"]) == 2
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", "/v1/assistant/conversations", token=token,
                                        params={"course": LMS_COURSE, "before": str(uuid4())}), 417, "ValidationError")
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", "/v1/assistant/conversations", token=token,
                                        params={"course": LMS_COURSE, "limit": "51"}), 417, "ValidationError")


# -- B3 ------------------------------------------------------------------------


_COLD_QUEUE = {
    "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "120",
    "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
    "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
}


def _wait_for_cold(ctx: j.JourneyContext, message_id: str, *, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = [row for row in _answer_jobs(ctx) if row["question_message_id"] == message_id]
        if rows and rows[0]["failure_kind"] == "model_cold_start" and rows[0]["state"] in ("pending", "processing"):
            return
        time.sleep(0.1)
    raise AssertionError(f"the answer never waited for the cold model: {_answer_jobs(ctx)}")


def test_while_the_gpu_wakes_both_channels_say_so_then_get_the_answer(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path, **_COLD_QUEUE)
    frappe = ctx.api.world.frappe
    gateway = ctx.api.world.gateway
    token = ctx.ids["mobile_token"]
    _raven_ask(ctx, "/مواد")
    _raven_ask(ctx, "/مادة 1")
    gateway.readiness_script = ["starting"] * 10_000  # the GPU is asleep until the script is cleared
    chats_before = len(gateway.chat_requests)

    # Raven: accepted, "⏳" posted, then the job waits for the model.
    question = frappe.post(frappe.dm(h.STUDENT_A), h.STUDENT_A, QUESTION)
    assert ctx.api.poll_inbox().accepted == 1
    [reply] = frappe.replies(question)
    assert reply["content"] == DEFAULT_PLACEHOLDER_TEXT
    _wait_for_cold(ctx, question)
    inbox = ctx.api.inbox()
    report = ctx.api.client.portal.call(inbox.reconciler.announce_model_waits)
    assert (report.waiting, report.notices) == (1, 1), report
    [reply] = frappe.replies(question)
    assert reply["content"] == DEFAULT_COLD_START_TEXT == "⏳ الموديل بيصحى، ممكن ياخد لحد 5 دقايق…"
    assert ctx.api.client.portal.call(inbox.reconciler.announce_model_waits).notices == 0, "edited once"

    # Mobile: the in-progress turn says the model is waking, in the app's language.
    request, data = _mobile_ask(ctx)
    _wait_for_cold(ctx, f"mobile:{request['request_id']}")
    data = j.mobile_data(j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{request['request_id']}", token=token))
    assert (data["status"], data["message"]) == ("request_in_progress", MODEL_WAKING_MESSAGE)
    assert len(gateway.chat_requests) == chats_before, "no model call while the GPU sleeps"

    # The model wakes: both answers arrive, the notice is replaced by the answer.
    gateway.readiness_script.clear()
    ctx.api.settle(timeout=60)
    [reply] = frappe.replies(question)
    assert reply["content"] not in (DEFAULT_COLD_START_TEXT, DEFAULT_PLACEHOLDER_TEXT) and "المصادر" in reply["content"]
    data = j.mobile_data(j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{request['request_id']}", token=token))
    assert data["status"] == "answered" and data["message"] == STATUS_MESSAGES["answered"]
    # After the answer the check finds nothing waiting and edits nothing.
    report = ctx.api.client.portal.call(inbox.reconciler.announce_model_waits)
    assert (report.waiting, report.notices) == (0, 0)
    [reply_after] = frappe.replies(question)
    assert reply_after["content"] == reply["content"]
