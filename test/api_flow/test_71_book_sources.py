"""Several books per question, and the cited sources under each answer (M13, T20).

api-flow-marker: m13-t20-book-sources-v1

A student lists the books of their courses with ``/كتب``, picks several with
``/كتب 1 3``, and a later question searches those books only.  Under every
library answer that cites a source, the server -- never the model -- appends
«المصادر» (no emoji since 3c2b076) with one line per *displayed* cited label (M5.8), naming the book
and its 1-based pages from the stored metadata.  An answer outside the
sources has no such line, and the line never returns to a later prompt.  The
model gateway and Raven are the in-process fakes (no network, no paid call).
"""
from __future__ import annotations

import json
import re
import time

from sqlalchemy import text

from scr.DB.schemas.native_library import CITED_SOURCES_HEADER, outside_sources_declared
from scr.integrations import assistant_commands as commands

from . import _harness as h
from . import _journey as j
from ._fakes import ChatScript
from .test_70_course_commands import (
    CHAPTER_2,
    CHAPTER_2_NAME,
    LESSON_2,
    LESSON_2_ALIAS,
    COURSE_2,
    COURSE_2_REF,
    NEPHROLOGY_TEXT,
    _calls,
    _command,
    _job,
    _publish,
    _seed_second_course,
    _send,
)
from .test_80_raven_rest_inbox import (
    LMS_CHAPTER, LMS_CHAPTER_ALIAS, LMS_COURSE, LMS_LESSON, LMS_LESSON_ALIAS, LMS_REF, _seed_lms_course,
)

# Each page is longer than ``page_kind.SPARSE_PAGE_WORDS`` (40) words, so the
# hybrid search (B14) reads both as body pages, not as a cover and a title.
_ATLAS_BODY = (
    " The atlas describes the clinical course, the bedside examination, the daily weights, the fluid"
    " balance, the renal function and the electrolytes that guide each adjustment of treatment over"
    " the following weeks of careful outpatient review."
)
HEART_PAGES = (
    "Heart failure atlas page one. Loop diuretics relieve congestion and breathlessness in heart failure." + _ATLAS_BODY,
    "Heart failure atlas page two. ACE inhibitors reduce mortality in chronic heart failure." + _ATLAS_BODY,
)
ARRHYTHMIA_TEXT = "Arrhythmia handbook. Beta blockers slow the ventricular rate in atrial fibrillation."
VALVE_TEXT = "Valve disease primer. Aortic stenosis causes exertional syncope and angina."


def _pdf(pages: tuple[str, ...]) -> bytes:
    """A small text PDF with one line of text on each page (pages numbered from 1)."""

    kids = " ".join(f"{3 + 2 * index} 0 R" for index in range(len(pages)))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
    ]
    font = 3 + 2 * len(pages)
    for index, value in enumerate(pages):
        stream = f"BT /F1 12 Tf 40 720 Td ({value}) Tj ET".encode("latin-1")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 {font} 0 R >> >> "
            f"/MediaBox [0 0 612 792] /Contents {4 + 2 * index} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(item)
        content.extend(b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


def _publish_pdf(ctx: j.JourneyContext, *, title: str, pages: tuple[str, ...], slug: str) -> str:
    accepted = j.ok(j.upload(
        ctx, path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, owner=h.MODERATOR,
        fields={"course_ref": LMS_REF, "chapter_ref": LMS_CHAPTER_ALIAS, "lesson_ref": LMS_LESSON_ALIAS, "title": title, "idempotency_key": j.key(slug)},
        filename=f"{slug}.pdf", content=_pdf(pages), media_type="application/pdf",
    ), 202)
    ctx.api.settle()
    path = f"/v1/admin/academic-resources/{accepted['resource_id']}/publication"
    j.ok(j.moderator(ctx, "PATCH", path, json_body={"published": True, "version_id": accepted["version_id"]}))
    return accepted["resource_id"]


def _world(start_api, world, tmp_path) -> j.JourneyContext:
    frappe = world.frappe
    frappe.add_user(h.STUDENT_A, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE, COURSE_2))
    frappe.add_user(h.STUDENT_B, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    frappe.add_user(h.MODERATOR, roles=("Moderator",), student_record=None)
    for course, title, chapter, lesson in ((LMS_COURSE, "Cardiology", LMS_CHAPTER, LMS_LESSON),
                                           (COURSE_2, "Nephrology", CHAPTER_2_NAME, LESSON_2)):
        frappe.site.put("LMS Course", {"name": course, "title": title, "published": 1})
        frappe.site.put("Course Lesson", {"name": lesson, "course": course, "chapter": chapter})
    env = {**h.rest_mode_environment(world, tmp_path), "LEGACY_BRIDGE_ROUTES_ENABLED": "true"}
    api = start_api("native+library", workers=True, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    _seed_lms_course(api)
    _seed_second_course(api)
    # Three Cardiology books and one Nephrology book.  The book menu is ordered
    # by course title, then book title: Arrhythmia, Heart failure, Valve, then
    # Nephrology.
    ctx.ids["atlas"] = _publish_pdf(ctx, title="Heart failure atlas", pages=HEART_PAGES, slug="atlas")
    ctx.ids["arrhythmia"] = _publish(ctx, course_ref=LMS_REF, chapter=LMS_CHAPTER_ALIAS, lesson=LMS_LESSON_ALIAS, title="Arrhythmia handbook",
                                     content=ARRHYTHMIA_TEXT, slug="arrhythmia")
    ctx.ids["valve"] = _publish(ctx, course_ref=LMS_REF, chapter=LMS_CHAPTER_ALIAS, lesson=LMS_LESSON_ALIAS, title="Valve disease primer",
                                content=VALVE_TEXT, slug="valve")
    ctx.ids["nephrology"] = _publish(ctx, course_ref=COURSE_2_REF, chapter=CHAPTER_2, lesson=LESSON_2_ALIAS, title="Nephrology notes",
                                     content=NEPHROLOGY_TEXT, slug="nephrology")
    ctx.api.settle()
    return ctx


def _selected_books(row: dict) -> set[str]:
    payload = json.loads(row["rag_library_selection_json"])
    return {book for entry in payload["courses"] for book in entry.get("public_resource_ids", ())}


def _ranked(ctx: j.JourneyContext, message_id: str) -> dict[str, dict]:
    """``S<rank>`` -> the recorded retrieval row (resource, pages, cited)."""

    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT selected_rank, rag_library_resource_id, rag_library_page, rag_library_pages_json, cited "
            "FROM retrieval_results WHERE raven_query_message_id = :message"
        ), {"message": message_id}).mappings().all()
    ranked = {}
    for row in rows:
        pages = json.loads(row["rag_library_pages_json"]) if row["rag_library_pages_json"] else (
            [row["rag_library_page"]] if row["rag_library_page"] is not None else []
        )
        ranked[f"S{row['selected_rank']}"] = {
            "resource": str(row["rag_library_resource_id"]), "pages": pages, "cited": bool(row["cited"]),
        }
    return ranked


def _block(reply: str) -> list[str]:
    opening = "\n\n" + CITED_SOURCES_HEADER + "\n"
    assert reply.count(opening) <= 1
    return reply.split(opening, 1)[1].split("\n") if opening in reply else []


def _expected_line(label: str, *, title: str, pages: list[int]) -> str:
    numbers = sorted(page + 1 for page in pages)
    if not numbers:
        return f"📝 {title}"
    if len(numbers) == 1:
        return f"📕 {title} — ص {numbers[0]}"
    assert numbers == list(range(numbers[0], numbers[-1] + 1)), numbers
    return f"📕 {title} — ص {numbers[0]}–{numbers[-1]}"


TITLES = {"atlas": "Heart failure atlas", "arrhythmia": "Arrhythmia handbook", "valve": "Valve disease primer",
          "nephrology": "Nephrology notes"}


def test_two_chosen_books_are_searched_alone_and_their_pages_are_printed_under_the_answer(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    title_of = {ctx.ids[key]: value for key, value in TITLES.items()}

    # /كتب with no course chosen lists every offered course's books, numbered.
    listed = _command(ctx, "/كتب")["reply"]
    assert commands._BOOKS_HEADER in listed
    for line in ("1. Arrhythmia handbook (Cardiology (LMS))", "2. Heart failure atlas (Cardiology (LMS))",
                 "3. Valve disease primer (Cardiology (LMS))", "4. Nephrology notes (Nephrology)"):
        assert line in listed, listed

    # Two books, by number.
    chosen = _command(ctx, "/كتب 2 3")["reply"]
    assert commands._BOOKS_CHOSEN in chosen
    assert "• Heart failure atlas" in chosen and "• Valve disease primer" in chosen
    shown = _command(ctx, "/مادتي")["reply"]
    assert commands._SHOW_BOOKS in shown and "• Heart failure atlas" in shown and "Arrhythmia" not in shown

    # The question searches those two books only, and the answer cites both.
    ctx.gateway.script = ChatScript(cite="all")
    before = _calls(ctx)
    asked = _send(ctx, "How are congestion and syncope treated?")
    assert _calls(ctx)[0] > before[0], "the question never reached the model"
    row = _job(ctx, asked["job_id"])
    assert row["answer_reason"] != "assistant_command"
    assert _selected_books(row) == {ctx.ids["atlas"], ctx.ids["valve"]}
    ranked = _ranked(ctx, asked["message_id"])
    assert {item["resource"] for item in ranked.values()} == {ctx.ids["atlas"], ctx.ids["valve"]}
    prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert "Beta blockers" not in prompt and "loop of Henle" not in prompt, "an unchosen book reached the prompt"

    # «📚 المصادر»: one line per cited label, in label order, with the book
    # title and the 1-based pages the server recorded -- not the model's.
    lines = _block(asked["reply"])
    cited = sorted((label for label, item in ranked.items() if item["cited"]), key=lambda label: int(label[1:]))
    assert cited and len(lines) == len(cited)
    for line, label in zip(lines, cited, strict=True):
        item = ranked[label]
        assert title_of[item["resource"]] in line, line
        assert not re.search(r"\[S[1-9][0-9]*\]", line), line
        if item["pages"]:
            assert line.endswith(_expected_line(label, title=title_of[item["resource"]], pages=item["pages"]).split(" — ", 1)[1]), line
        else:
            assert "ص " not in line, "unpaginated text must not invent a page"
    # The two-page atlas: the printed page numbers are its real pages 1 and 2.
    atlas_pages = {
        int(number) for line in lines if "Heart failure atlas" in line
        for number in re.findall(r"\d+", line.split("ص", 1)[1])
    }
    assert atlas_pages == {1, 2}, lines
    assert all("Valve disease primer" not in line or "ص" not in line for line in lines), "a text file has no pages"
    # The model's own text is untouched above the block.
    assert not re.search(r"\[S[1-9][0-9]*\]", asked["reply"])

    # A follow-up: the earlier answer is history, its source line is not.
    ctx.gateway.script = ChatScript()
    before = _calls(ctx)
    follow = _send(ctx, "And which drug reduces mortality?")
    follow_prompt = json.dumps(ctx.gateway.chat_requests[before[0]:], ensure_ascii=False)
    assert "How are congestion and syncope treated?" in follow_prompt
    # v8 carries history as escaped conversation data, not top-level assistant
    # messages. Inspect that exact section: current source text cannot satisfy
    # this assertion even when it shares the same book title.
    previous_body = asked["reply"].split("\n\n" + CITED_SOURCES_HEADER + "\n", 1)[0]
    assert previous_body.strip()
    history_turns = []
    for request in ctx.gateway.chat_requests[before[0]:]:
        for message in request.get("messages") or []:
            content = message.get("content")
            if not isinstance(content, str):
                continue
            for encoded in re.findall(
                r"<conversation_history_json>\n(.*?)\n</conversation_history_json>", content, re.S,
            ):
                history_turns.extend(json.loads(encoded))
    assistant_history = [turn["content"] for turn in history_turns if turn["role"] == "assistant"]
    assert previous_body in assistant_history, "the exact previous assistant body was lost from history"
    assert all(CITED_SOURCES_HEADER not in body for body in assistant_history), "source block leaked into history"
    assert _block(follow["reply"]), "a cited follow-up has its own source line"


def test_an_uncited_answer_has_no_source_line(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    _command(ctx, "/كتب")
    _command(ctx, "/كتب 2")
    ctx.gateway.script = ChatScript(cite="none")
    asked = _send(ctx, "What is the history of cardiology?")
    reply = asked["reply"]
    # Declared outside the sources by the closing no-sources footer (3c2b076).
    # Student-modes plan 2026-11-09 (owner): no fixed footer.
    assert not reply.endswith(j.outside_sources_footer("en")) and not outside_sources_declared(reply), reply[-160:]
    assert CITED_SOURCES_HEADER not in reply and _block(reply) == []
    with ctx.api.app.state.raven_chat_session_factory() as session:
        stored = session.execute(text(
            "SELECT answer_content, answer_decision_json FROM rag_chat_jobs WHERE id = :id"
        ), {"id": asked["job_id"]}).mappings().one()
    assert stored["answer_content"] == reply
    assert json.loads(stored["answer_decision_json"])["outcome"] == "outside_sources"


def test_choosing_courses_again_drops_the_books_and_answers_from_whole_courses(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    _command(ctx, "/مواد")
    _command(ctx, "/مادة 1")  # Cardiology
    listed = _command(ctx, "/كتب")["reply"]
    # Only the chosen course's books, without the course name.
    assert "1. Arrhythmia handbook\n" in listed and "Nephrology" not in listed
    _command(ctx, "/كتب 1")
    asked = _send(ctx, "How is the ventricular rate slowed?")
    assert _selected_books(_job(ctx, asked["job_id"])) == {ctx.ids["arrhythmia"]}
    # A bare number after /مواد again picks a course, and drops the books.
    _command(ctx, "/مواد")
    assert "• Cardiology" in _command(ctx, "1")["reply"]
    asked = _send(ctx, "How is the ventricular rate slowed?")
    row = _job(ctx, asked["job_id"])
    assert _selected_books(row) == set()
    assert {entry["course_ref"] for entry in json.loads(row["rag_library_selection_json"])["courses"]} == {LMS_REF}
    # /الغاء clears books and courses: plain chat.
    _command(ctx, "/كتب")
    _command(ctx, "2")  # a bare number after /كتب picks a book
    assert _command(ctx, "/الغاء")["reply"] == commands._CLEARED
    plain = _send(ctx, "Thanks!")
    assert _job(ctx, plain["job_id"])["rag_library_selection_json"] is None


def test_a_book_whose_course_the_student_left_is_refused_with_a_notice(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path)
    _command(ctx, "/كتب")
    _command(ctx, "/كتب 4")  # Nephrology notes
    asked = _send(ctx, "Where do loop diuretics act?")
    assert _selected_books(_job(ctx, asked["job_id"])) == {ctx.ids["nephrology"]}

    # The enrolment in Nephrology ends: the chosen book is no longer allowed.
    frappe = ctx.api.world.frappe
    creation = frappe.site.documents["User"][h.STUDENT_A]["creation"]
    [enrolment] = [name for name, row in frappe.site.documents["LMS Enrollment"].items()
                   if row["member"] == h.STUDENT_A and row["course"] == COURSE_2]
    frappe.site.delete("LMS Enrollment", enrolment)
    assert frappe.site.documents["User"][h.STUDENT_A]["creation"] == creation
    # Allow the default 15-second fresh-identity cache to expire.
    time.sleep(16)
    before = _calls(ctx)
    refused = _send(ctx, "Where do loop diuretics act?")
    assert _calls(ctx) == before, "a question on a book of a course the student left reached the model"
    row = _job(ctx, refused["job_id"])
    assert row["answer_reason"] == "assistant_command" and row["rag_library_selection_json"] is None
    assert "«Nephrology notes»" in refused["reply"] and commands._RESEND in refused["reply"]
    # The book left the choice; the list no longer offers it.
    listed = _command(ctx, "/كتب")["reply"]
    assert "Nephrology notes" not in listed and "1. Arrhythmia handbook" in listed


def test_course_2_is_a_real_second_course() -> None:
    """Guard the fixture: the Nephrology course is not the default one."""

    assert COURSE_2_REF != LMS_REF and COURSE_2 != LMS_COURSE
