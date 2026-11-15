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

import time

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
    token = ctx.ids["mobile_token"]
    auth_counts = (frappe.introspect_calls.count(token), frappe.logged_user_calls.count(token))
    # The account epoch is resolved between two token checks before caching.
    assert auth_counts == (2, 1)
    j.mobile_turn(ctx)
    assert (frappe.introspect_calls.count(token), frappe.logged_user_calls.count(token)) == auth_counts
    j.mobile_turns(ctx)
    assert (frappe.introspect_calls.count(token), frappe.logged_user_calls.count(token)) == auth_counts
    j.mobile_courses(ctx)
    assert (frappe.introspect_calls.count(token), frappe.logged_user_calls.count(token)) == auth_counts
    j.mobile_course_lessons(ctx)
    assert (frappe.introspect_calls.count(token), frappe.logged_user_calls.count(token)) == auth_counts
    assert LMS_LESSON in ctx.ids["mobile_lesson_names"], "the listed name is the LMS lesson ask selects by"

    answered = ctx.ids["mobile_answered"]
    assert answered["status"] == "answered" and answered["course"] == LMS_COURSE and answered["lesson"] is None
    assert "المصادر" not in answered["answer"], "the server's sources block is carried by citations[], not the text"
    [citation] = answered["citations"]
    # ``number`` is the answer text's ``{{1}}`` (2026-11-03); the guideline has no pages.
    assert citation == {"type": "published_course_lesson", "file_id": None, "number": 1, "course": LMS_COURSE, "lesson": LMS_LESSON,
                        "title": "Heart failure guideline", "page": None, "chapter_number": None,
                        "lesson_number": None, "excerpt": None}
    assert "{{1}}" in answered["answer"]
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


def test_a_students_own_file_is_uploaded_indexed_searched_private_and_deleted(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    ctx.api.world.frappe.add_user(h.STUDENT_B, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    j.mobile_upload_files(ctx)
    j.mobile_list_files(ctx)

    # A whole-course question now searches the student's ready file with the course's books.
    _request, data = _ask(ctx, question="How do loop diuretics work?")
    ctx.api.settle()
    assert "Daily weights guide the dose" in json.dumps(ctx.gateway.chat_requests, ensure_ascii=False)

    # Another student of the same course never sees it: not listed, not deletable.
    token_b = ctx.api.world.frappe.issue_token(h.STUDENT_B)
    listed = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/files", token=token_b,
                                         params={"course": LMS_COURSE}))
    assert ctx.ids["mobile_file"] not in {item["file_id"] for item in listed["files"]}
    j.frappe_refused(ctx, j.mobile_call(ctx, "DELETE", f"/v1/assistant/files/{ctx.ids['mobile_file']}", token=token_b),
                     404, "DoesNotExistError")

    j.mobile_delete_file(ctx)
    ctx.api.settle()
    remaining = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/files", token=ctx.ids["mobile_token"],
                                            params={"course": LMS_COURSE}))
    assert ctx.ids["mobile_file"] not in {item["file_id"] for item in remaining["files"] if item["status"] != "deleting"}


def _refusal_message(payload: dict) -> str:
    [message] = json.loads(payload["_server_messages"])
    return json.loads(message)["message"]


def _my_file_ids(ctx: j.JourneyContext, token: str) -> set[str]:
    listed = j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/files", token=token, params={"course": LMS_COURSE}))
    return {item["file_id"] for item in listed["files"]}


def test_file_uploads_are_all_or_nothing_and_deletes_are_safe_to_repeat(db, start_api, api_flow_world, tmp_path) -> None:
    """Plan 1.2-1.4 (2026-11-10): batch refusal, reused request_id, repeated and foreign deletes."""
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    ctx.api.world.frappe.add_user(h.STUDENT_B, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    token, token_b = ctx.ids["mobile_token"], ctx.api.world.frappe.issue_token(h.STUDENT_B)
    note = ("batch-notes.txt", b"Loop diuretics act on the thick ascending limb.", "text/plain")

    # 1.3: one refused file in a batch stages none of them.
    refused = j.frappe_refused(ctx, j.mobile_upload(ctx, token=token, course=LMS_COURSE, request_id=str(uuid4()),
                                                    files=[note, ("run.exe", b"MZ\x00", "application/octet-stream")]),
                               417, "ValidationError")
    assert _refusal_message(refused) == "The file was refused (type, size or name)."
    assert _my_file_ids(ctx, token) == set()

    # 1.4: the same request_id with a different file at the same position says so.
    request_id = str(uuid4())
    [uploaded] = j.mobile_data(j.mobile_upload(ctx, token=token, course=LMS_COURSE, request_id=request_id,
                                               files=[note]), 202)["files"]
    reused = j.frappe_refused(ctx, j.mobile_upload(ctx, token=token, course=LMS_COURSE, request_id=request_id,
                                                   files=[("other.txt", b"Different notes.", "text/plain")]),
                              417, "ValidationError")
    assert _refusal_message(reused) == "request_id was already used with different files."
    assert _my_file_ids(ctx, token) == {uploaded["file_id"]}
    ctx.api.settle()

    # 1.2: a repeated delete is the same 202 while the file is on its way out ...
    path = f"/v1/assistant/files/{uploaded['file_id']}"
    for _attempt in range(2):
        assert j.mobile_data(j.mobile_call(ctx, "DELETE", path, token=token), 202) == {
            "file_id": uploaded["file_id"], "status": "deleting"}
    # ... and another student gets 404 in every state, never a hint that it exists.
    j.frappe_refused(ctx, j.mobile_call(ctx, "DELETE", path, token=token_b), 404, "DoesNotExistError")
    # The library's delete job may still be running when ``settle`` returns
    # under a loaded full-suite run, so read until it has finished (bounded).
    deadline = time.monotonic() + 15
    while True:
        ctx.api.settle()
        with ctx.api.app.state.raven_chat_session_factory() as session:
            state = session.execute(text("SELECT publication_state FROM rag_library_resources WHERE id = :id"),
                                    {"id": uploaded["file_id"]}).scalar_one()
        if state == "deleted" or time.monotonic() > deadline:
            break
        time.sleep(0.2)
    assert state == "deleted"
    # Once the deletion completed, the owner gets 404 too.
    j.frappe_refused(ctx, j.mobile_call(ctx, "DELETE", path, token=token), 404, "DoesNotExistError")
    j.frappe_refused(ctx, j.mobile_call(ctx, "DELETE", path, token=token_b), 404, "DoesNotExistError")


class _MemoryImages:
    """The chat Redis of the image path (api_flow has no sync Redis): one dict for API and dispatcher."""

    values: dict[str, bytes] = {}

    def __init__(self, redis_url: str) -> None:
        del redis_url

    def put(self, key, content, *, ttl_seconds):
        assert 600 <= ttl_seconds <= 86_400
        type(self).values[key] = content

    def get(self, key):
        return type(self).values.get(key)

    def delete(self, key):
        type(self).values.pop(key, None)


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 90, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_a_question_with_an_image_is_answered_from_that_image_and_the_image_is_then_deleted(
    db, start_api, api_flow_world, tmp_path, monkeypatch,
) -> None:
    import base64
    from hashlib import sha256

    import httpx

    import scr.integrations.frappe_rest.composition as rest_composition

    _MemoryImages.values = {}
    monkeypatch.setattr(rest_composition, "mobile_image_store", lambda _settings, *, redis_url: _MemoryImages(redis_url))
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    png = _png()
    seen: list[bytes] = []
    original = ctx.gateway._answer_text

    def answer(payload):
        parts = [part for message in payload.get("messages", []) if isinstance(message.get("content"), list)
                 for part in message["content"] if part.get("type") == "image_url"]
        if parts:
            assert "response_format" not in payload, "v4: free text, never JSON"
            seen.append(base64.b64decode(parts[0]["image_url"]["url"].split(",", 1)[1], validate=True))
            return "A blue square diagram."
        return original(payload)

    monkeypatch.setattr(ctx.gateway, "_answer_text", answer)
    request_id = str(uuid4())
    request = httpx.Request("POST", "http://multipart.invalid/", data={
        "course": LMS_COURSE, "question": "What does this image show?", "request_id": request_id,
    }, files={"image": ("diagram.png", png, "image/png")})
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], body=request.read(),
                             content_type=request.headers["content-type"])
    j.mobile_data(response)
    assert len(_MemoryImages.values) == 1, "the image waits for the dispatcher"
    ctx.api.settle()

    from scr.shared.image_input import prepare_question_image
    assert [sha256(item).digest() for item in seen] == [sha256(prepare_question_image(png)).digest()], (
        "the model saw exactly the prepared JPEG of that image")
    turn = _turn(ctx, request_id)
    # No excerpt passes the relevance floor (2026-11-03), so the image alone is
    # answered on the image-only path: ``answered``, with no citation.
    assert turn["status"] == "answered" and "blue square" in (turn["answer"] or ""), turn
    assert turn["citations"] == [], turn
    assert _MemoryImages.values == {}, "the image is deleted once the answer is stored"

    # Not an image: refused before any job, nothing stored.
    bad = httpx.Request("POST", "http://multipart.invalid/", data={
        "course": LMS_COURSE, "question": "And this?", "request_id": str(uuid4()),
    }, files={"image": ("notes.txt", b"plain text", "image/png")})
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"],
                                        body=bad.read(), content_type=bad.headers["content-type"]),
                     417, "ValidationError")
    assert _MemoryImages.values == {}


def test_a_question_with_two_images_sends_both_in_order_and_deletes_both(
    db, start_api, api_flow_world, tmp_path, monkeypatch,
) -> None:
    import base64
    import io
    from hashlib import sha256

    import httpx
    from PIL import Image

    import scr.integrations.frappe_rest.composition as rest_composition
    from scr.shared.image_input import prepare_question_image

    _MemoryImages.values = {}
    monkeypatch.setattr(rest_composition, "mobile_image_store", lambda _settings, *, redis_url: _MemoryImages(redis_url))
    ctx = _mobile(start_api, api_flow_world, tmp_path)

    def png(colour) -> bytes:
        buffer = io.BytesIO()
        Image.new("RGB", (64, 48), colour).save(buffer, format="PNG")
        return buffer.getvalue()

    first, second = png((200, 20, 20)), png((20, 20, 200))
    seen: list[list[bytes]] = []
    original = ctx.gateway._answer_text

    def answer(payload):
        parts = [part for message in payload.get("messages", []) if isinstance(message.get("content"), list)
                 for part in message["content"] if part.get("type") == "image_url"]
        if parts:
            seen.append([base64.b64decode(part["image_url"]["url"].split(",", 1)[1]) for part in parts])
            return "The first view is red and the second is blue."
        return original(payload)

    monkeypatch.setattr(ctx.gateway, "_answer_text", answer)
    request_id = str(uuid4())
    request = httpx.Request("POST", "http://multipart.invalid/", data={
        "course": LMS_COURSE, "question": "Compare these two views.", "request_id": request_id,
    }, files=[("image", ("pa.png", first, "image/png")), ("image", ("lateral.png", second, "image/png"))])
    j.mobile_data(j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], body=request.read(),
                                content_type=request.headers["content-type"]))
    assert len(_MemoryImages.values) == 2
    ctx.api.settle()

    assert [[sha256(item).digest() for item in call] for call in seen] == [
        [sha256(prepare_question_image(first)).digest(), sha256(prepare_question_image(second)).digest()]
    ], "the model saw both prepared images, in the order they were sent"
    assert "second is blue" in (_turn(ctx, request_id)["answer"] or "")
    assert _MemoryImages.values == {}, "both images are deleted once the answer is stored"

    five = httpx.Request("POST", "http://multipart.invalid/", data={
        "course": LMS_COURSE, "question": "And these?", "request_id": str(uuid4()),
    }, files=[("image", (f"{index}.png", first, "image/png")) for index in range(5)])
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"], body=five.read(),
                             content_type=five.headers["content-type"])
    j.frappe_refused(ctx, response, 417, "ValidationError")
    assert _MemoryImages.values == {}


def test_the_chats_selection_reaches_the_dispatcher_end_to_end(db, start_api, api_flow_world, tmp_path) -> None:
    """2026-11-04: ``material: none`` asks the model alone; a lesson selection searches only that lesson."""
    ctx = _mobile(start_api, api_flow_world, tmp_path)

    embeddings_before = len(ctx.gateway.embedding_inputs)
    request, data = _ask(ctx, material="none", question="Say hello in one sentence.")
    if data["status"] == "request_in_progress":
        ctx.api.settle()
        data = _turn(ctx, request["request_id"])
    assert data["status"] in {"answered", "no_sources"} and data["answer"], data
    assert data["citations"] == [], "the model alone cites nothing"
    assert len(ctx.gateway.embedding_inputs) == embeddings_before, "no library search for material none"

    request, data = _ask(ctx, material="selection", lessons=[LMS_LESSON])
    if data["status"] == "request_in_progress":
        ctx.api.settle()
        data = _turn(ctx, request["request_id"])
    assert data["status"] == "answered", data
    assert {citation["lesson"] for citation in data["citations"]} == {LMS_LESSON}

    # Production 2026-11-04: ``none`` AFTER a question on material.  The
    # conversation is bound to that material, and the model alone is still
    # accepted (the binding is released, as Raven's ``/الغاء`` does).
    request, data = _ask(ctx, material="none", question="And now without the book: say goodbye.")
    if data["status"] == "request_in_progress":
        ctx.api.settle()
        data = _turn(ctx, request["request_id"])
    assert data["status"] in {"answered", "no_sources"} and data["citations"] == [], data
    # ... and the course again afterwards: a new binding, answered from the book.
    request, data = _ask(ctx, material="selection", lessons=[LMS_LESSON], question="What do loop diuretics do?")
    if data["status"] == "request_in_progress":
        ctx.api.settle()
        data = _turn(ctx, request["request_id"])
    assert data["status"] == "answered" and data["citations"], data

    # A file id that is not the student's is refused, never "not enrolled".
    response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"],
                             json_body=j.mobile_body(ctx, files=[str(uuid4())]))
    j.frappe_refused(ctx, response, 417, "ValidationError")


def test_each_conversation_id_is_its_own_history_and_omitting_it_is_the_old_conversation(
    db, start_api, api_flow_world, tmp_path
) -> None:
    """W6 (2026-11-05): conversations within one course, like Raven threads; backwards compatible."""

    ctx = _mobile(start_api, api_flow_world, tmp_path)
    token = ctx.ids["mobile_token"]
    conversation = str(uuid4())
    default, _ = _ask(ctx)
    inside, _ = _ask(ctx, conversation_id=conversation)
    ctx.api.settle()
    second, _ = _ask(ctx, conversation_id=conversation, question="And what about diuretic resistance?")
    ctx.api.settle()
    answers = {row["question_message_id"]: row for row in _jobs(ctx) if row["kind"] == "answer"}
    channel_of = {request["request_id"]: answers[f"mobile:{request['request_id']}"]["channel_id"]
                  for request in (default, inside, second)}
    assert channel_of[inside["request_id"]] == channel_of[second["request_id"]] != channel_of[default["request_id"]]
    assert all(row["state"] == "delivered" for row in answers.values())

    def listed(**params) -> dict:
        return j.mobile_data(j.mobile_call(ctx, "GET", "/v1/assistant/turns", token=token, params=params))

    only = listed(course=LMS_COURSE, conversation_id=conversation)
    assert [turn["request_id"] for turn in only["turns"]] == [second["request_id"], inside["request_id"]]
    # 2026-11-05: the history carries each question as asked, so the app can redraw it.
    assert [turn["question"] for turn in only["turns"]] == [second["question"], inside["question"]]
    assert only["conversation_id"] == conversation
    everything = listed(course=LMS_COURSE)
    assert len(everything["turns"]) == 3 and everything["conversation_id"] is None, "unchanged without the filter"
    # 2026-11-10: a conversation_id without a course names a general conversation (it was 417); none here.
    assert listed(conversation_id=conversation)["turns"] == []
    # One turn, read inside its conversation; as another conversation's it does not exist.
    path = f"/v1/assistant/turns/{inside['request_id']}"
    assert j.mobile_data(j.mobile_call(ctx, "GET", path, token=token,
                                       params={"conversation_id": conversation}))["status"] == "answered"
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", path, token=token, params={"conversation_id": str(uuid4())}),
                     404, "DoesNotExistError")
    # The same request_id in another conversation is another question: refused.
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token,
                                        json_body={**inside, "conversation_id": str(uuid4())}), 417, "ValidationError")


def test_a_question_without_course_is_a_general_conversation_with_its_own_history(
    db, start_api, api_flow_world, tmp_path
) -> None:
    """Plan wave 3 (2026-11-10): ``course`` is optional with ``material: none`` (or images); old shapes unchanged."""

    ctx = _mobile(start_api, api_flow_world, tmp_path)
    token = ctx.ids["mobile_token"]
    def enrolment_checks() -> int:
        # The ask's own check reads one row of one course (``limit_page_length=1``);
        # the dispatcher's library reads list every course and are not counted.
        return len([request for request in ctx.api.world.frappe.requests("GET", "LMS Enrollment")
                    if request.url.params.get("limit_page_length") == "1"])

    in_course, _ = _ask(ctx)
    ctx.api.settle()
    enrollment_reads = enrolment_checks()
    assert enrollment_reads >= 1
    general = {"question": "What is a good way to memorise the cranial nerves?", "request_id": str(uuid4())}
    first = j.mobile_data(j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body=general))
    assert first["course"] is None and first["status"] == "request_in_progress"
    ctx.api.settle()
    follow_up = {"question": "And the order of their exits?", "request_id": str(uuid4()), "material": "none"}
    j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body=follow_up)
    chats = len(ctx.gateway.chat_requests)
    ctx.api.settle()
    # The follow-up's prompt carries the general conversation's earlier question, not the course's.
    prompt = json.dumps(ctx.gateway.chat_requests[chats:], ensure_ascii=False)
    assert general["question"] in prompt and j.MOBILE_QUESTION not in prompt
    answers = {row["question_message_id"]: row for row in _jobs(ctx) if row["kind"] == "answer"}
    channel_of = {request["request_id"]: answers[f"mobile:{request['request_id']}"]["channel_id"]
                  for request in (in_course, general, follow_up)}
    assert channel_of[general["request_id"]] == channel_of[follow_up["request_id"]] != channel_of[in_course["request_id"]]
    assert all(row["state"] == "delivered" for row in answers.values())
    # Neither course-less question read an enrolment.
    assert enrolment_checks() == enrollment_reads
    # Read back, long-polled (already final: returns at once), listed apart from the course.
    read = j.mobile_data(j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{general['request_id']}", token=token,
                                       params={"wait": "5"}))
    assert read["status"] in {"answered", "no_sources"} and read["course"] is None and read["answer"]

    def listed(path: str, **params) -> dict:
        return j.mobile_data(j.mobile_call(ctx, "GET", path, token=token, params=params))

    assert [turn["request_id"] for turn in listed("/v1/assistant/turns", general="true")["turns"]] == [
        follow_up["request_id"], general["request_id"]]
    assert [turn["request_id"] for turn in listed("/v1/assistant/turns", course=LMS_COURSE)["turns"]] == [
        in_course["request_id"]]
    assert len(listed("/v1/assistant/turns")["turns"]) == 3, "no filter: every turn, as before"
    conversations = listed("/v1/assistant/conversations")
    assert conversations["course"] is None
    assert [(row["conversation_id"], row["turn_count"]) for row in conversations["conversations"]] == [(None, 2)]
    # A course-less question that needs course material is refused; an invalid wait too.
    j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body={
        "question": "Search my course", "request_id": str(uuid4()), "material": "course"}), 417, "ValidationError")
    j.frappe_refused(ctx, j.mobile_call(ctx, "GET", f"/v1/assistant/turns/{general['request_id']}", token=token,
                                        params={"wait": "soon"}), 417, "ValidationError")


def test_an_image_with_no_text_is_a_question_as_the_image_like_raven(
    db, start_api, api_flow_world, tmp_path, monkeypatch,
) -> None:
    """Parity with Raven B1 (2026-11-10): a multipart ask with images and no ``question`` is answered from the
    images, the text after them is the reply-language line, and no text without an image is still 417."""

    import base64

    import httpx

    import scr.integrations.frappe_rest.composition as rest_composition
    from scr.shared.language import LANGUAGE_RULE_HEADER, image_language_rule

    _MemoryImages.values = {}
    monkeypatch.setattr(rest_composition, "mobile_image_store", lambda _settings, *, redis_url: _MemoryImages(redis_url))
    ctx = _mobile(start_api, api_flow_world, tmp_path)
    token = ctx.ids["mobile_token"]
    texts: list[str] = []
    images: list[bytes] = []
    original = ctx.gateway._answer_text

    def answer(payload):
        for message in payload.get("messages", []):
            if isinstance(message.get("content"), list):
                parts = message["content"]
                kinds = [part.get("type") for part in parts]
                if "image_url" in kinds:
                    assert kinds.index("image_url") < kinds.index("text"), "the image comes before the text"
                    images.extend(base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                                  for part in parts if part.get("type") == "image_url")
                    texts.extend(part["text"] for part in parts if part.get("type") == "text")
                    return "صورة مربع أزرق."
        return original(payload)

    monkeypatch.setattr(ctx.gateway, "_answer_text", answer)
    request_id = str(uuid4())
    # No course and no question: an image-only question in the general conversation.
    request = httpx.Request("POST", "http://multipart.invalid/", data={"request_id": request_id},
                            files={"image": ("diagram.png", _png(), "image/png")})
    first = j.mobile_data(j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, body=request.read(),
                                        content_type=request.headers["content-type"]))
    assert first["question"] in ("", None) and first["course"] is None
    ctx.api.settle()
    turn = _turn(ctx, request_id)
    assert turn["status"] == "answered" and "مربع أزرق" in (turn["answer"] or ""), turn
    assert len(images) == 1
    assert texts == [LANGUAGE_RULE_HEADER + image_language_rule("ar")], "the reply-language line, never a written question"
    [job] = [row for row in _jobs(ctx) if row["kind"] == "answer"]
    assert job["state"] == "delivered"
    assert not [row for row in _jobs(ctx) if row["kind"] == "summary"], "no text, no summary (history never shows it)"
    assert _MemoryImages.values == {}
    # The same request_id replays the same turn (the digest binds the empty text).
    replay = httpx.Request("POST", "http://multipart.invalid/", data={"request_id": request_id},
                           files={"image": ("diagram.png", _png(), "image/png")})
    again = j.mobile_data(j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, body=replay.read(),
                                        content_type=replay.headers["content-type"]))
    assert again["turn_id"] == turn["turn_id"]
    # A follow-up with text in the same (general) conversation is answered too.
    follow_up, _ = _ask(ctx, course=None, material="none", question="What colour was it?")
    ctx.api.settle()
    assert _turn(ctx, follow_up["request_id"])["status"] in {"answered", "no_sources"}
    # No text and no image: the usual 417, nothing stored.
    for body in ({"request_id": str(uuid4())}, {"request_id": str(uuid4()), "question": ""}):
        j.frappe_refused(ctx, j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token,
                                            json_body={**body, "course": LMS_COURSE}), 417, "ValidationError")
    assert len([row for row in _jobs(ctx) if row["kind"] == "answer"]) == 2
