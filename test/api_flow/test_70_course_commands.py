"""Course selection by chat command (M13, T15), through the real app and dispatcher.

api-flow-marker: m13-t15-course-commands-v1

In the no-patch MVP the Raven bridge sends no library selection.  A student
picks courses in the DM itself: ``/مواد`` lists the enrolled courses that hold
indexed content, a number (``/مادة 2``, or ``٢`` after the list) chooses, and
``/مادتي`` / ``/الغاء`` show and clear the choice.  Every command is answered
by the dispatcher with a fixed Arabic reply -- no retrieval, no model call --
and a later question is answered from the chosen courses only.  The model
gateway and Raven are the in-process fakes (no network, no paid call).
"""
from __future__ import annotations

import json

from sqlalchemy import text

from scr.integrations import assistant_commands as commands
from scr.stores.library.contracts import AcademicNodeInput, LibraryActor, canonical_course_ref
from scr.stores.library.core import LibraryRepository

from . import _harness as h
from . import _journey as j

COURSE_2 = "api-flow-course-2"
COURSE_2_REF = canonical_course_ref(h.PROGRAM, 2, h.SEMESTER, COURSE_2)
CHAPTER_2 = "chapter:api-flow-nephrology"
NEPHROLOGY_TEXT = "Nephrology notes: loop diuretics act on the thick ascending limb of the loop of Henle."


def _seed_second_course(api) -> None:
    actor = LibraryActor(h.MODERATOR, frozenset({"moderator"}), frozenset())
    with api.app.state.raven_chat_session_factory() as session, session.begin():
        repository = LibraryRepository(session)
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system="api-flow", source_id="course-2", source_context=h.PROGRAM,
            local_alias="course:api-flow-2", kind="course", title="Nephrology",
            course_source_id=COURSE_2, course_ref=COURSE_2_REF, study_level=2, semester_ref=h.SEMESTER,
        ))
        repository.import_academic_node(actor=actor, node=AcademicNodeInput(
            source_system="api-flow", source_id="chapter-2", source_context=COURSE_2_REF,
            local_alias=CHAPTER_2, kind="chapter", title="Diuretics", parent_alias="course:api-flow-2",
            course_ref=COURSE_2_REF, study_level=2, semester_ref=h.SEMESTER,
        ))


def _publish(ctx: j.JourneyContext, *, course_ref: str, chapter: str, title: str, content: str, slug: str) -> str:
    accepted = j.ok(j.upload(
        ctx, path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, owner=h.MODERATOR,
        fields={"course_ref": course_ref, "chapter_ref": chapter, "title": title, "idempotency_key": j.key(slug)},
        filename=f"{slug}.txt", content=content.encode(),
    ), 202)
    ctx.api.settle()
    path = f"/v1/admin/academic-resources/{accepted['resource_id']}/publication"
    j.ok(j.moderator(ctx, "PATCH", path, json_body={"published": True, "version_id": accepted["version_id"]}))
    return accepted["resource_id"]


def _world(start_api) -> j.JourneyContext:
    api = start_api("native+library", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    _seed_second_course(api)
    # Student A takes both courses; student B only the first.
    ctx.bridge.add_user(h.STUDENT_A, roles=("Student",), program=h.PROGRAM, courses=(h.COURSE, COURSE_2))
    j.bootstrap(ctx)
    ctx.ids["cardiology"] = _publish(ctx, course_ref=h.COURSE_REF, chapter=h.CHAPTER, title="Heart failure guideline",
                                     content=j.PUBLIC_TEXT, slug="cardiology")
    ctx.ids["nephrology"] = _publish(ctx, course_ref=COURSE_2_REF, chapter=CHAPTER_2, title="Nephrology notes",
                                     content=NEPHROLOGY_TEXT, slug="nephrology")
    ctx.api.settle()
    return ctx


def _send(ctx: j.JourneyContext, content: str, *, owner: str = h.STUDENT_A, channel: str = j.CHANNEL_A) -> dict:
    """Post one student message the way the no-patch bridge hands it over (no selection)."""

    message = ctx.bridge.post(channel, content)
    payload = j.job_body(ctx, owner=owner, channel=channel, message_id=message.message_id, question=content,
                         selection=False)
    assert "library_selection" not in payload
    accepted = j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=owner, channel=channel), 202)
    ctx.api.settle()
    delivered = {item["job_id"]: item for item in ctx.bridge.deliveries}
    assert accepted["job_id"] in delivered, "the reply was never delivered to Raven"
    return {"message_id": message.message_id, "job_id": accepted["job_id"], "reply": delivered[accepted["job_id"]]["reply"]}


def _calls(ctx: j.JourneyContext) -> tuple[int, int, int]:
    return len(ctx.gateway.chat_requests), len(ctx.gateway.embedding_inputs), len(ctx.gateway.rerank_requests)


def _job(ctx: j.JourneyContext, job_id: str) -> dict:
    with ctx.api.app.state.raven_chat_session_factory() as session:
        row = session.execute(text(
            "SELECT state, answer_reason, rag_library_selection_json, rag_library_selection_version "
            "FROM rag_chat_jobs WHERE id = :id"
        ), {"id": job_id}).mappings().one()
    return dict(row)


def _command(ctx: j.JourneyContext, content: str, **kwargs) -> dict:
    """A command: answered, delivered, and not one model, embedding or rerank call."""

    before = _calls(ctx)
    sent = _send(ctx, content, **kwargs)
    assert _calls(ctx) == before, f"{content!r} reached the model gateway"
    row = _job(ctx, sent["job_id"])
    assert row["answer_reason"] == "assistant_command"
    assert row["rag_library_selection_json"] is None
    return sent


def _selected_course_refs(row: dict) -> set[str]:
    payload = json.loads(row["rag_library_selection_json"])
    return {entry["course_ref"] for entry in payload["courses"]}


def test_a_student_lists_picks_switches_and_clears_courses_by_chat_command(db, start_api) -> None:
    ctx = _world(start_api)

    # /مواد lists only A's enrolled courses that hold indexed content, numbered.
    listed = _command(ctx, "/مواد")["reply"]
    assert commands._LIST_HEADER in listed
    assert "1. Cardiology" in listed and "2. Nephrology" in listed
    # B is enrolled only in Cardiology, and never sees Nephrology.
    other = _command(ctx, "/courses", owner=h.STUDENT_B, channel=j.CHANNEL_B)["reply"]
    assert "1. Cardiology" in other and "Nephrology" not in other

    # An Arabic-Indic digit after the list chooses course 2.
    chosen = _command(ctx, "٢")["reply"]
    assert "• Nephrology" in chosen and "Cardiology" not in chosen

    # A question now answers from Nephrology alone.
    before = _calls(ctx)
    asked = _send(ctx, "How do loop diuretics work?")
    assert _calls(ctx)[0] > before[0], "the question never reached the model"
    row = _job(ctx, asked["job_id"])
    assert row["answer_reason"] != "assistant_command"
    assert _selected_course_refs(row) == {COURSE_2_REF}
    first_epoch = row["rag_library_selection_version"]
    retrieved = j._retrieved_resources(ctx, asked["message_id"])
    assert retrieved and {resource for resource, _ in retrieved} == {ctx.ids["nephrology"]}
    prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert "thick ascending limb" in prompt
    assert "ACE inhibitors" not in prompt, "an unselected course reached the prompt"
    # Commands and their replies are not conversation content.
    assert "/مواد" not in prompt and commands._LIST_HEADER not in prompt

    # Switching courses opens a new material epoch.
    assert "• Cardiology" in _command(ctx, "/مادة 1")["reply"]
    assert "• Cardiology" in _command(ctx, "/مادتي")["reply"]
    asked = _send(ctx, "What relieves congestion in heart failure?")
    row = _job(ctx, asked["job_id"])
    assert _selected_course_refs(row) == {h.COURSE_REF}
    assert row["rag_library_selection_version"] == first_epoch + 1
    assert {resource for resource, _ in j._retrieved_resources(ctx, asked["message_id"])} == {ctx.ids["cardiology"]}

    # Both at once.
    both = _command(ctx, "/مادة 1 2")["reply"]
    assert "• Cardiology" in both and "• Nephrology" in both
    asked = _send(ctx, "Compare the two treatments.")
    assert _selected_course_refs(_job(ctx, asked["job_id"])) == {h.COURSE_REF, COURSE_2_REF}

    # /الغاء returns to plain chat: no selection, no retrieval.
    assert _command(ctx, "/الغاء")["reply"] == commands._CLEARED
    before = _calls(ctx)
    plain = _send(ctx, "Thanks, and what is a good study schedule?")
    row = _job(ctx, plain["job_id"])
    assert row["rag_library_selection_json"] is None and row["answer_reason"] != "assistant_command"
    after = _calls(ctx)
    assert after[0] > before[0] and after[1:] == before[1:], "plain chat must not search the library"
    # Plain chat reads the whole Raven thread, yet no command or command reply
    # is fed back to the model; the earlier real question still is.
    plain_prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert "How do loop diuretics work?" in plain_prompt
    for command_text in ("/مواد", "/مادة 1", "/الغاء", commands._LIST_HEADER, commands._CLEARED, commands._CHOSEN):
        assert command_text not in plain_prompt, f"{command_text!r} was fed back to the model"

    # No command produced a summary or title job of its own, and no answer
    # failed.  (A long thread may defer its summary by design:
    # ``native_summary_coverage_deferred`` once the bounded history page is full.)
    with ctx.api.app.state.raven_chat_session_factory() as session:
        failed = session.execute(text(
            "SELECT kind, failure_kind FROM rag_chat_jobs WHERE state = 'failed' AND kind = 'answer'"
        )).all()
        followups = set(session.execute(text(
            "SELECT followup.question_message_id FROM rag_chat_jobs AS followup "
            "JOIN rag_chat_jobs AS answer ON answer.question_message_id = followup.question_message_id "
            "AND answer.kind = 'answer' AND answer.answer_reason = 'assistant_command' "
            "WHERE followup.kind IN ('summary', 'title')"
        )).scalars())
    assert failed == [], failed
    assert followups == set(), "a command reply enqueued a summary or a title"


def test_a_course_the_student_left_is_dropped_with_a_clear_notice(db, start_api) -> None:
    ctx = _world(start_api)
    _command(ctx, "/مواد")
    _command(ctx, "/مادة 1")
    asked = _send(ctx, "What relieves congestion in heart failure?")
    assert _selected_course_refs(_job(ctx, asked["job_id"])) == {h.COURSE_REF}

    # The student leaves Cardiology (enrolment ended in the LMS / programme).
    ctx.bridge.add_user(h.STUDENT_A, roles=("Student",), program=h.PROGRAM, courses=(COURSE_2,))
    before = _calls(ctx)
    notice = _send(ctx, "And what about diuretic resistance?")
    assert _calls(ctx) == before, "a question on a withdrawn course must not reach the model"
    row = _job(ctx, notice["job_id"])
    assert row["answer_reason"] == "assistant_command" and row["rag_library_selection_json"] is None
    assert "«Cardiology»" in notice["reply"] and commands._DROPPED_ALL in notice["reply"]
    assert commands._RESEND in notice["reply"]
    # The choice is gone and the binding released: the next question is plain chat.
    plain = _send(ctx, "And what about diuretic resistance?")
    row = _job(ctx, plain["job_id"])
    assert row["answer_reason"] != "assistant_command" and row["rag_library_selection_json"] is None
    # The list no longer offers it.
    listed = _command(ctx, "/مواد")["reply"]
    assert "Cardiology" not in listed and "1. Nephrology" in listed


def test_numbers_are_a_question_until_a_list_was_shown_and_bad_numbers_are_explained(db, start_api) -> None:
    ctx = _world(start_api)
    before = _calls(ctx)
    plain = _send(ctx, "2")
    assert _calls(ctx)[0] > before[0], "a bare number before any list is an ordinary message"
    assert _job(ctx, plain["job_id"])["answer_reason"] != "assistant_command"
    assert _command(ctx, "/مادة 1")["reply"] == commands._NEED_MENU
    _command(ctx, "/مواد")
    assert "9" in _command(ctx, "/مادة ٩")["reply"]
    assert _command(ctx, "/مادة")["reply"] == commands._USAGE
    assert _command(ctx, "/مادتي")["reply"] == commands._SHOW_NONE


# ---------------------------------------------------------------------------
# Review fixes: images, and a choice acceptance could not scope
# ---------------------------------------------------------------------------


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _install_images(ctx: j.JourneyContext) -> dict[str, dict]:
    """Teach the fake bridge the two image reader methods (bytes stay server-side)."""

    import base64
    from hashlib import sha256

    from ._fakes import json_response

    images: dict[str, dict] = {}
    bridge = ctx.bridge

    def attachment(payload):
        channel = bridge._owned_channel(payload)
        item = images.get(payload.get("attachment_id"))
        if channel is None or item is None or item["message_id"] != payload.get("question_message_id"):
            return None, None
        content = item["content"]
        return {
            "attachment_id": payload["attachment_id"], "source_message_id": item["message_id"],
            "source_revision": 0, "server_handle": f"/private/files/{payload['attachment_id']}.png",
            "media_type": "image/png", "byte_size": len(content), "sha256": sha256(content).hexdigest(),
        }, content

    def resolve(payload):
        evidence, _ = attachment(payload)
        if evidence is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        return json_response(200, {"message": {"attachment": evidence}})

    def read(payload):
        evidence, content = attachment(payload)
        if evidence is None:
            return json_response(404, {"exc_type": "DoesNotExistError"})
        return json_response(200, {"message": {
            "attachment": evidence, "content_base64": base64.b64encode(content).decode("ascii"),
        }})

    bridge._m_native_reader_resolve_native_image_reference = resolve
    bridge._m_native_reader_read_native_image = read
    return images


def _send_image(ctx: j.JourneyContext, images: dict, content: str, *, owner: str = h.STUDENT_A,
                channel: str = j.CHANNEL_A) -> dict:
    """An image message as the no-patch bridge hands it over: an id, no selection."""

    message = ctx.bridge.post(channel, content)
    attachment_id = f"img-{message.message_id}"
    images[attachment_id] = {"message_id": message.message_id, "content": _png()}
    payload = j.job_body(ctx, owner=owner, channel=channel, message_id=message.message_id, question=content,
                         selection=False)
    payload["image_attachment_id"] = attachment_id
    accepted = j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=owner, channel=channel), 202)
    ctx.api.settle()
    delivered = {item["job_id"]: item for item in ctx.bridge.deliveries}
    assert accepted["job_id"] in delivered, "the reply was never delivered to Raven"
    return {"message_id": message.message_id, "job_id": accepted["job_id"], "reply": delivered[accepted["job_id"]]["reply"],
            "attachment_id": attachment_id}


def test_an_image_is_read_inside_the_chosen_course_and_never_dropped_without_one(db, start_api, monkeypatch) -> None:
    ctx = _world(start_api)
    original_answer = ctx.gateway._answer_text
    image_payloads = []
    def educational_answer(payload):
        has_image = any(isinstance(m.get("content"), list) and
            any(p.get("type") == "image_url" for p in m["content"]) for m in payload.get("messages", []))
        if has_image:
            # v4 (2026-11-03): an image question answers in free text, never JSON.
            assert "response_format" not in payload
            assert payload["max_tokens"] <= 1024, "an image answer has its own, shorter ceiling"
            import base64
            from hashlib import sha256
            image_parts = [part for message in payload["messages"] if isinstance(message.get("content"), list)
                           for part in message["content"] if part.get("type") == "image_url"]
            assert len(image_parts) == 1
            uri = image_parts[0]["image_url"]["url"]
            # The model reads the prepared JPEG of the student's image (scr/shared/image_input.py).
            from scr.shared.image_input import prepare_question_image
            assert uri.startswith("data:image/jpeg;base64,")
            assert sha256(base64.b64decode(uri.split(",", 1)[1], validate=True)).digest() == sha256(
                prepare_question_image(_png())).digest()
            image_payloads.append(payload)
            return "The visible red diagram needs clearer detail for a certain interpretation."
        return original_answer(payload)
    monkeypatch.setattr(ctx.gateway, "_answer_text", educational_answer)
    images = _install_images(ctx)

    # No course chosen: not a 422, not silently dropped -- a fixed reply.
    before = _calls(ctx)
    unscoped = _send_image(ctx, images, "What does this diagram show?")
    assert unscoped["reply"] == commands.IMAGE_NEEDS_COURSE
    assert _calls(ctx) == before, "an image with no chosen course must not reach the model"
    assert image_payloads == []
    row = _job(ctx, unscoped["job_id"])
    assert row["answer_reason"] == "assistant_command" and row["rag_library_selection_json"] is None

    # After /مادة the image is part of the rebuilt selection.
    _command(ctx, "/مواد")
    _command(ctx, "/مادة 1")
    before = _calls(ctx)
    scoped = _send_image(ctx, images, "Explain this image of heart failure.")
    row = _job(ctx, scoped["job_id"])
    assert row["answer_reason"] != "assistant_command"
    selection = json.loads(row["rag_library_selection_json"])
    assert _selected_course_refs(row) == {h.COURSE_REF}
    assert [image["attachment_id"] for image in selection["images"]] == [scoped["attachment_id"]]
    assert _calls(ctx)[0] > before[0], "the scoped image question never reached the model"
    assert len(image_payloads) == 1
    with ctx.api.app.state.raven_chat_session_factory() as session:
        raw_decision = session.execute(text(
            "SELECT answer_decision_json FROM rag_chat_jobs WHERE id = :id"
        ), {"id": scoped["job_id"]}).scalar_one()
    decision = json.loads(raw_decision)
    assert decision["prompt_version"] == "raven-native-image-interpretation-mixed-v5"
    assert "response_kind" not in decision
    assert decision["outcome"] == "outside_sources" and decision["source_count"] > 0
    assert decision["valid_citation_count"] == decision["unknown_citation_count"] == 0
    assert "observation_kind" not in decision and "service_grounding_outcome" not in decision
    assert "visible red diagram" in scoped["reply"]
    # The fixed reply to the first image is not conversation content.
    prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert commands.IMAGE_NEEDS_COURSE not in prompt


def test_a_choice_the_api_cannot_scope_gets_a_fixed_reply_not_a_plain_answer(db, start_api) -> None:
    """The API and the worker run apart: the API's view must not turn into a plain answer.

    Here the API has no library runtime while the worker's catalogue says the
    chosen course is fine.  The question was accepted as an assistant turn,
    and the worker answers it with a fixed line -- no model, no retrieval.
    """

    ctx = _world(start_api)
    _command(ctx, "/مواد")
    _command(ctx, "/مادة 1")
    runtime = ctx.api.app.state.rag_library_runtime
    assert runtime is not None
    ctx.api.app.state.rag_library_runtime = None
    try:
        before = _calls(ctx)
        refused = _send(ctx, "What relieves congestion in heart failure?")
    finally:
        ctx.api.app.state.rag_library_runtime = runtime
    assert refused["reply"] == commands.SELECTION_UNRESOLVED
    assert _calls(ctx) == before, "an unscoped question with a chosen course reached the model"
    row = _job(ctx, refused["job_id"])
    assert row["answer_reason"] == "assistant_command" and row["rag_library_selection_json"] is None
    # The choice itself is untouched; once the API can scope it again, it does.
    asked = _send(ctx, "What relieves congestion in heart failure?")
    assert _selected_course_refs(_job(ctx, asked["job_id"])) == {h.COURSE_REF}
    prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert commands.SELECTION_UNRESOLVED not in prompt


def test_a_student_lists_chooses_and_deletes_own_files_by_chat_command(db, start_api) -> None:
    """2026-11-05 parity: ``/ملفاتي``, ``/ملف``, ``/امسح`` -- the Raven form of the mobile ``files``."""

    ctx = _world(start_api)
    uploaded = j.ok(j.upload(
        ctx, path="/v1/data/documents", purpose=j.LIB, owner=h.STUDENT_A,
        fields={"course_ref": h.COURSE_REF, "title": "My cardiology notes", "idempotency_key": j.key("own-file")},
        filename="my-notes.txt", content=j.PRIVATE_A_TEXT.encode(),
    ), 202)
    ctx.api.settle()

    # A course comes first.
    assert "/مواد" in _command(ctx, "/ملفاتي")["reply"]
    _command(ctx, "/مواد")
    _command(ctx, "/مادة 1")
    listed = _command(ctx, "/ملفاتي")["reply"]
    assert "1. my-notes.txt" in listed and "✅" in listed
    chosen = _command(ctx, "/ملف 1")["reply"]
    assert "• my-notes.txt" in chosen

    # A question now searches that file only -- no course chapter.
    asked = _send(ctx, "What do my notes say?")
    row = _job(ctx, asked["job_id"])
    assert row["answer_reason"] != "assistant_command"
    courses = json.loads(row["rag_library_selection_json"])["courses"]
    assert [entry["course_ref"] for entry in courses] == [h.COURSE_REF]
    assert courses[0]["chapter_refs"] == [] and courses[0]["private_resource_ids"] == [uploaded["resource_id"]]
    assert {resource for resource, _ in j._retrieved_resources(ctx, asked["message_id"])} <= {uploaded["resource_id"]}

    # /امسح deletes it through the library and drops it from the choice.
    deleted = _command(ctx, "/امسح 1")["reply"]
    assert "my-notes.txt" in deleted and commands._FILE_DELETED.split("«")[0] in deleted
    ctx.api.settle()
    with ctx.api.app.state.raven_chat_session_factory() as session:
        state = session.execute(text(
            "SELECT publication_state FROM rag_library_resources WHERE id = :id"
        ), {"id": uploaded["resource_id"]}).scalar_one()
    assert state in {"deletion_pending", "deleted"}
    assert "مفيش ملفات" in _command(ctx, "/ملفاتي")["reply"] or "my-notes.txt" not in _command(ctx, "/مادتي")["reply"]
