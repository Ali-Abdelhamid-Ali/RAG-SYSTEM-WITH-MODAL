"""Raven lessons and own-files commands (2026-11-05, parity with the mobile ``lessons``/``files``).

``/دروس``, ``/درس``, ``/ملفاتي``, ``/ملف``, ``/امسح`` are answered from the stored
state and what the library offers now, with no model call; the stored v3
selection round-trips and keeps v1/v2 documents byte-identical.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState, ScopedEntry
from scr.integrations import raven_job_service as jobs
from scr.integrations.assistant_commands import (
    MATERIAL_COMMAND_KINDS,
    LessonLine,
    OwnFileLine,
    execute_assistant_command,
    execute_material_command,
    needs_material,
    parse_assistant_command,
)
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.management import SelectableChapter, SelectableCourse, SelectableLesson

STUDENT = "student@example.invalid"
KEY = "lms-course/" + "a" * 64
COURSE = SelectableCourse(KEY, "Anatomy", (KEY,), 2, lms_course="ANAT-1")
CHOSEN = CourseSelectionState(menu=(CourseMenuEntry(KEY, "Anatomy"),), selected=(KEY,))
LESSONS = (
    LessonLine("lms:lesson:" + "1" * 64, "Ch 1 — Cornea", KEY),
    LessonLine("lms:lesson:" + "2" * 64, "Ch 1 — Lens", KEY),
    LessonLine("lms:lesson:" + "3" * 64, "Ch 2 — Retina", KEY),
)
READY, PENDING = str(uuid4()), str(uuid4())
FILES = (
    OwnFileLine(READY, "notes.pdf", KEY, "active"),
    OwnFileLine(PENDING, "draft.docx", KEY, "processing"),
)


def cmd(text: str):
    command = parse_assistant_command(text)
    assert command is not None, text
    return command


@pytest.mark.parametrize(("text", "kind", "numbers"), [
    ("/دروس", "lessons", ()), ("/lessons", "lessons", ()), ("/درس 3 5", "lesson_select", (3, 5)),
    ("/ملفاتي", "files", ()), ("/ملف 2", "file_select", (2,)), ("/امسح 2", "file_delete", (2,)),
    ("/deletefile 1", "file_delete", (1,)),
])
def test_the_new_commands_parse(text, kind, numbers):
    command = cmd(text)
    assert (command.kind, command.numbers) == (kind, numbers)
    assert command.kind in MATERIAL_COMMAND_KINDS


def test_delete_takes_exactly_one_file():
    assert cmd("/امسح 1 2").numbers == ()


def test_lessons_need_a_chosen_course():
    turn = execute_material_command(cmd("/دروس"), CourseSelectionState(), lessons=LESSONS)
    assert "/مواد" in turn.text and turn.state is None


def test_lessons_are_listed_and_chosen_by_number():
    listed = execute_material_command(cmd("/دروس"), CHOSEN, lessons=LESSONS)
    assert "1. Ch 1 — Cornea" in listed.text and "3. Ch 2 — Retina" in listed.text
    state = listed.state
    assert state.numbers_for == "lessons" and len(state.lesson_menu) == 3
    chosen = execute_material_command(cmd("/درس 1 3"), state, lessons=LESSONS)
    assert [entry.title for entry in chosen.state.lessons] == ["Ch 1 — Cornea", "Ch 2 — Retina"]
    assert chosen.state.lessons[0].course == KEY
    # A bare number refers to the lesson list once it was shown.
    bare = parse_assistant_command("2")
    assert needs_material(bare, state) == "lessons"
    assert execute_material_command(bare, state, lessons=LESSONS).state.lessons[0].title == "Ch 1 — Lens"
    assert "مفيش درس برقم 9" in execute_material_command(cmd("/درس 9"), state, lessons=LESSONS).text


def test_own_files_list_with_status_and_only_ready_ones_are_chosen():
    listed = execute_material_command(cmd("/ملفاتي"), CHOSEN, files=FILES)
    assert "notes.pdf — ✅ جاهز" in listed.text and "draft.docx — ⏳ بيتجهز" in listed.text
    state = listed.state
    assert execute_material_command(cmd("/ملف 1"), state, files=FILES).state.files[0].ref == READY
    refused = execute_material_command(cmd("/ملف 2"), state, files=FILES)
    assert "مش جاهز" in refused.text and refused.state is None


def test_no_own_files_tells_the_student_how_to_add_one():
    turn = execute_material_command(cmd("/ملفاتي"), CHOSEN, files=())
    assert "ابعتلي هنا أي ملف" in turn.text


def test_delete_names_the_file_and_drops_it_from_the_choice():
    state = execute_material_command(cmd("/ملفاتي"), CHOSEN, files=FILES).state
    state = execute_material_command(cmd("/ملف 1"), state, files=FILES).state
    turn = execute_material_command(cmd("/امسح 1"), state, files=FILES)
    assert turn.delete_file == READY and "notes.pdf" in turn.text
    assert all(entry.ref != READY for entry in turn.state.files + turn.state.file_menu)


def test_choosing_courses_again_or_clearing_drops_lessons_and_files():
    state = execute_material_command(cmd("/دروس"), CHOSEN, lessons=LESSONS).state
    state = execute_material_command(cmd("/درس 1"), state, lessons=LESSONS).state
    reselected = execute_assistant_command(cmd("/مادة 1"), state, (COURSE,))
    assert reselected.state.lessons == () and reselected.state.files == ()
    cleared = execute_assistant_command(cmd("/الغاء"), state, (COURSE,))
    assert cleared.state.lessons == () and cleared.clear_library_binding
    shown = execute_assistant_command(cmd("/مادتي"), state, (COURSE,))
    assert "الدروس المختارة" in shown.text and "Ch 1 — Cornea" in shown.text


def test_the_v3_document_round_trips_and_older_shapes_stay_byte_identical():
    state = CourseSelectionState(
        selected=(KEY,), lessons=(ScopedEntry(LESSONS[0].ref, "Cornea", KEY),),
        files=(ScopedEntry(READY, "notes.pdf", KEY),), numbers_for="files",
    )
    assert CourseSelectionState.from_json(state.canonical_json) == state
    assert '"format":"assistant-course-selection-v3"' in state.canonical_json
    assert CHOSEN.canonical_json.startswith('{"format":"assistant-course-selection-v1"')
    with pytest.raises(ValueError):
        CourseSelectionState(selected=(KEY,), books=("book-1",), lessons=(ScopedEntry(LESSONS[0].ref, "x", KEY),))


class _Management:
    def __init__(self) -> None:
        self.deleted = []

    def list_selectable_courses(self, *, actor):
        return (COURSE,)

    def list_course_lessons(self, *, actor, course_key):
        return (SelectableChapter("ch1", "Ch 1", 1, (
            SelectableLesson("Cornea Lesson", "Cornea", 1, True, ref="lms:lesson:" + "c" * 64),
            SelectableLesson("Empty Lesson", "Empty", 2, False, ref="lms:lesson:" + "e" * 64),
        )),)

    def list_private_resources_page(self, *, actor, course_ref, cursor, limit):
        item = SimpleNamespace(resource_id=READY, source_name="notes.pdf", title="notes", state="active")
        return SimpleNamespace(items=(item,), next_cursor=None)

    def request_resource_deletion(self, *, actor, resource_id):
        self.deleted.append((actor.owner_user_id, str(resource_id)))
        return ()


class _Identity:
    def resolve(self, *, owner_user_id):
        return LibraryActor(owner_user_id, frozenset(), frozenset({KEY}))


def test_the_catalog_reads_lessons_with_material_files_and_deletes_through_the_library():
    management = _Management()
    catalog = jobs._NativeLibraryActorResolver(identity_resolver=_Identity(), expected_site="s", management=management)
    from scr.stores.library.contracts import canonical_lms_course_ref

    lessons = catalog.course_lessons(owner_user_id=STUDENT, course_keys=(KEY,))
    assert [line.title for line in lessons] == ["Ch 1 — Cornea"]
    assert lessons[0].course == canonical_lms_course_ref("ANAT-1")
    files = catalog.own_files(owner_user_id=STUDENT, course_keys=(KEY,))
    assert [(line.title, line.state) for line in files] == [("notes.pdf", "active")]
    assert catalog.delete_own_file(owner_user_id=STUDENT, file_id=READY)
    assert management.deleted == [(STUDENT, READY)]
    assert not catalog.delete_own_file(owner_user_id=STUDENT, file_id="not-a-uuid")


def test_a_file_already_being_deleted_or_gone_is_deleted_for_the_student():
    """Parity with the mobile DELETE (2026-11-10): no "library unavailable" for a repeated /امسح."""

    from scr.stores.library.contracts import LibraryAccessDenied, LibraryConflict

    class Refusing:
        def __init__(self, error):
            self.error = error

        def request_resource_deletion(self, *, actor, resource_id):
            raise self.error

    def delete_with(error):
        catalog = jobs._NativeLibraryActorResolver(
            identity_resolver=_Identity(), expected_site="s", management=Refusing(error))
        return catalog.delete_own_file(owner_user_id=STUDENT, file_id=READY)

    assert delete_with(LibraryConflict("being deleted", code="resource_being_deleted"))
    assert delete_with(LibraryConflict("deleted", code="resource_deleted"))
    assert not delete_with(LibraryConflict("other"))
    assert not delete_with(LibraryAccessDenied("not yours"))
