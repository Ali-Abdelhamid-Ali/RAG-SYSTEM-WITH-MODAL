"""Mirrors ``scr/integrations/assistant_commands.py`` (M13, T15).

Parsing (every spelling a student may type), the fixed Arabic replies, and the
state transition each command makes -- all pure, no database or service.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from scr.DB.crud.jobs import ASSISTANT_TURN_ANSWER_REASON
from scr.DB.schemas import native_library
from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState
from scr.integrations import assistant_commands as commands
from scr.integrations.assistant_commands import (
    AssistantCommand,
    execute_assistant_command,
    normalize_command_text,
    parse_assistant_command,
    unavailable_selection_turn,
)

ANATOMY = "lms-course/" + "a" * 64
PHYSIOLOGY = "lms-course/" + "b" * 64
PHARMACOLOGY = "course/" + "c" * 64


@dataclass(frozen=True)
class Offered:
    ref: str
    title: str
    course_refs: tuple[str, ...] = ()
    chapter_count: int = 3


OFFERED = (
    Offered(ANATOMY, "علم التشريح", (ANATOMY,)),
    Offered(PHYSIOLOGY, "Physiology", (PHYSIOLOGY,)),
    Offered(PHARMACOLOGY, "Pharmacology", (PHARMACOLOGY,)),
)
MENU = tuple(CourseMenuEntry(course.ref, course.title) for course in OFFERED)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("/مواد", AssistantCommand("list")),
    ("  /المواد  ", AssistantCommand("list")),
    ("/courses", AssistantCommand("list")),
    ("/COURSES", AssistantCommand("list")),
    ("／مواد", AssistantCommand("list")),  # full-width slash (NFKC)
    ("/مادة 2", AssistantCommand("select", (2,))),
    ("/ماده 2", AssistantCommand("select", (2,))),
    ("/مادة2", AssistantCommand("select", (2,))),
    ("/مادة ٢", AssistantCommand("select", (2,))),  # Arabic-Indic digit
    ("/مادة ۳", AssistantCommand("select", (3,))),  # Persian digit
    ("/course 1 3", AssistantCommand("select", (1, 3))),
    ("/مادة ١، ٣", AssistantCommand("select", (1, 3))),
    ("/مادة 1,3,1", AssistantCommand("select", (1, 3))),
    ("/مادة", AssistantCommand("select", ())),
    ("/مادة كيمياء", AssistantCommand("select", ())),
    ("2", AssistantCommand("select", (2,), bare=True)),
    ("١ ٣", AssistantCommand("select", (1, 3), bare=True)),
    ("‏٢‏", AssistantCommand("select", (2,), bare=True)),  # RTL marks around a digit
    ("/مادتي", AssistantCommand("show")),
    ("/مادتى", AssistantCommand("show")),  # alef maqsura
    ("/موادي", AssistantCommand("show")),
    ("/mycourses", AssistantCommand("show")),
    ("/الغاء", AssistantCommand("clear")),
    ("/إلغاء", AssistantCommand("clear")),  # hamza
    ("/الـغاء", AssistantCommand("clear")),  # tatweel
    ("/clear", AssistantCommand("clear")),
    # 2026-11-10 (plan 1.5): back to the general mode, the model alone.
    ("/عام", AssistantCommand("clear")),
    ("/general", AssistantCommand("clear")),
])
def test_every_spelling_of_a_command_parses(text: str, expected: AssistantCommand) -> None:
    assert parse_assistant_command(text) == expected


@pytest.mark.parametrize("text", [
    "What relieves congestion in heart failure?",
    "ما هي أعراض قصور القلب؟",
    "/help me",  # 2026-11-10: /help is the index; extra words make it a question
    "/مواد كتير",  # extra words after a list command: a question
    "/clear everything",
    "123",  # three digits: not a menu number
    " ".join(str(number) for number in range(1, 52)),  # more than fifty numbers
    "2 + 2",
    "",
    "   ",
])
def test_anything_else_is_a_question(text: str) -> None:
    assert parse_assistant_command(text) is None


def test_normalization_folds_digits_letters_case_and_spacing() -> None:
    assert normalize_command_text("  /إلغاء   ١٢ ") == "/الغاء 12"
    assert normalize_command_text("/COURSES") == "/courses"


def test_the_answer_reason_is_the_one_the_job_ledger_stores() -> None:
    assert commands.ASSISTANT_COMMAND_ANSWER_REASON == ASSISTANT_TURN_ANSWER_REASON == "assistant_command"


def test_the_selection_bounds_restate_the_native_selection_bounds() -> None:
    from scr.stores.library import management

    assert commands.MAX_SELECTED_COURSE_REFS == native_library._MAX_SELECTION_COURSES == management.WHOLE_COURSE_MAX_COURSE_REFS
    assert commands.MAX_SELECTED_CHAPTERS == native_library._MAX_SELECTION_ITEMS == management.WHOLE_COURSE_MAX_CHAPTERS


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def test_list_numbers_the_offered_courses_and_snapshots_the_menu() -> None:
    turn = execute_assistant_command(AssistantCommand("list"), CourseSelectionState(), OFFERED)
    assert "1. علم التشريح" in turn.text and "2. Physiology" in turn.text and "3. Pharmacology" in turn.text
    assert turn.state == CourseSelectionState(menu=MENU)
    assert turn.clear_library_binding is False


def test_list_marks_the_chosen_courses() -> None:
    state = CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY,))
    turn = execute_assistant_command(AssistantCommand("list"), state, OFFERED)
    assert "2. Physiology  ✓" in turn.text and "1. علم التشريح\n" in turn.text
    assert turn.state.selected == (PHYSIOLOGY,)


def test_list_with_nothing_offered_says_so_and_releases_a_choice() -> None:
    state = CourseSelectionState(menu=MENU, selected=(ANATOMY,))
    turn = execute_assistant_command(AssistantCommand("list"), state, ())
    assert commands._NO_COURSES in turn.text
    assert "علم التشريح" in turn.text  # the withdrawn course is named
    assert turn.state == CourseSelectionState()
    assert turn.clear_library_binding is True


def test_select_by_number_replaces_the_choice_from_the_snapshot() -> None:
    state = CourseSelectionState(menu=MENU, selected=(ANATOMY,))
    turn = execute_assistant_command(AssistantCommand("select", (2, 3)), state, OFFERED)
    assert turn.state == CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY, PHARMACOLOGY))
    assert "• Physiology" in turn.text and "• Pharmacology" in turn.text and commands._ASK in turn.text
    assert turn.clear_library_binding is False


def test_numbers_follow_the_snapshot_not_the_current_catalogue_order() -> None:
    # The library now lists a new course first; "2" still means the second
    # line the student read.
    reordered = (Offered("lms-course/" + "0" * 64, "Anatomy II"), *OFFERED)
    turn = execute_assistant_command(AssistantCommand("select", (2,)), CourseSelectionState(menu=MENU), reordered)
    assert turn.state.selected == (PHYSIOLOGY,)


def test_select_needs_a_menu_numbers_in_range_and_offered_courses() -> None:
    assert execute_assistant_command(AssistantCommand("select", (1,)), CourseSelectionState(), OFFERED).text == commands._NEED_MENU
    usage = execute_assistant_command(AssistantCommand("select", ()), CourseSelectionState(menu=MENU), OFFERED)
    assert usage.text == commands._USAGE and usage.state is None
    out = execute_assistant_command(AssistantCommand("select", (4, 9)), CourseSelectionState(menu=MENU), OFFERED)
    assert "4، 9" in out.text and out.state is None
    gone = execute_assistant_command(AssistantCommand("select", (1,)), CourseSelectionState(menu=MENU), OFFERED[1:])
    assert "علم التشريح" in gone.text and gone.state is None


def test_select_refuses_more_than_one_selection_can_hold() -> None:
    wide = tuple(Offered(f"course/{index}", f"C{index}", (f"course/{index}",), 30) for index in range(3))
    menu = tuple(CourseMenuEntry(course.ref, course.title) for course in wide)
    turn = execute_assistant_command(AssistantCommand("select", (1, 2)), CourseSelectionState(menu=menu), wide)
    assert "50" in turn.text and turn.state is None
    many = tuple(Offered(f"course/{index}", f"C{index}", (f"course/{index}a", f"course/{index}b"), 1) for index in range(5))
    menu = tuple(CourseMenuEntry(course.ref, course.title) for course in many)
    turn = execute_assistant_command(AssistantCommand("select", (1, 2, 3, 4, 5)), CourseSelectionState(menu=menu), many)
    assert turn.state is None and "8" in turn.text


def test_show_lists_the_choice_or_says_there_is_none() -> None:
    none = execute_assistant_command(AssistantCommand("show"), CourseSelectionState(menu=MENU), OFFERED)
    assert none.text == commands._SHOW_NONE
    some = execute_assistant_command(AssistantCommand("show"), CourseSelectionState(menu=MENU, selected=(ANATOMY,)), OFFERED)
    assert "• علم التشريح" in some.text and some.clear_library_binding is False


def test_clear_drops_the_choice_keeps_the_menu_and_releases_the_binding() -> None:
    turn = execute_assistant_command(AssistantCommand("clear"), CourseSelectionState(menu=MENU, selected=(ANATOMY,)), OFFERED)
    assert turn.text == commands._CLEARED
    assert turn.state == CourseSelectionState(menu=MENU)
    assert turn.clear_library_binding is True
    nothing = execute_assistant_command(AssistantCommand("clear"), CourseSelectionState(), OFFERED)
    assert nothing.text == commands._CLEARED_NOTHING and nothing.clear_library_binding is True


def test_every_command_drops_a_withdrawn_course_and_names_it() -> None:
    state = CourseSelectionState(menu=MENU, selected=(ANATOMY, PHYSIOLOGY))
    turn = execute_assistant_command(AssistantCommand("show"), state, OFFERED[1:])
    assert "«علم التشريح»" in turn.text
    assert turn.state.selected == (PHYSIOLOGY,)
    assert turn.clear_library_binding is False
    last = execute_assistant_command(AssistantCommand("show"), CourseSelectionState(menu=MENU, selected=(ANATOMY,)), OFFERED[1:])
    assert last.state.selected == () and last.clear_library_binding is True


def test_a_question_whose_course_was_withdrawn_is_not_answered() -> None:
    state = CourseSelectionState(menu=MENU, selected=(ANATOMY, PHYSIOLOGY))
    turn = unavailable_selection_turn(state, dropped_refs=(ANATOMY,), over_limit=False)
    assert "«علم التشريح»" in turn.text and "• Physiology" in turn.text and commands._RESEND in turn.text
    assert turn.state.selected == (PHYSIOLOGY,) and turn.clear_library_binding is False
    alone = unavailable_selection_turn(CourseSelectionState(menu=MENU, selected=(ANATOMY,)), dropped_refs=(ANATOMY,), over_limit=False)
    assert commands._DROPPED_ALL in alone.text and alone.state.selected == () and alone.clear_library_binding is True
    large = unavailable_selection_turn(state, dropped_refs=(), over_limit=True)
    assert large.text == commands._SELECTION_TOO_LARGE and large.state is None


def test_a_course_with_no_menu_snapshot_is_named_by_its_known_title() -> None:
    """T17 §9-ز: a course the LMS button chose has no menu snapshot."""

    button = CourseSelectionState(selected=(ANATOMY, PHYSIOLOGY))
    assert commands.untitled_course_refs(button) == (ANATOMY, PHYSIOLOGY)
    assert commands.untitled_course_refs(CourseSelectionState(menu=MENU, selected=(ANATOMY,))) == ()
    known = {ANATOMY: " علم\tالتشريح ", PHYSIOLOGY: "   "}

    listed = execute_assistant_command(AssistantCommand("list"), button, (), known_titles=known)
    assert "المادة «علم التشريح» مبقتش ضمن موادك" in listed.text
    # A blank or missing title still falls back.
    assert "المادة «مادة» مبقتش ضمن موادك" in listed.text
    assert "«مادة»" in execute_assistant_command(AssistantCommand("list"), button, ()).text
    # The snapshot wins over a known title.
    snapshot = CourseSelectionState(menu=MENU, selected=(ANATOMY,))
    assert "«علم التشريح»" in execute_assistant_command(
        AssistantCommand("list"), snapshot, (), known_titles={ANATOMY: "Other"},
    ).text

    dropped = unavailable_selection_turn(
        CourseSelectionState(selected=(ANATOMY, PHARMACOLOGY)), dropped_refs=(ANATOMY,), over_limit=False,
        known_titles={ANATOMY: "Anatomy", PHARMACOLOGY: "Pharmacology"},
    )
    assert "«Anatomy»" in dropped.text and "• Pharmacology" in dropped.text
    books_gone = unavailable_selection_turn(
        CourseSelectionState(selected=(ANATOMY,), books=("book-1",)), dropped_refs=(), over_limit=False,
        dropped_books=("book-1",), known_titles={ANATOMY: "Anatomy"},
    )
    assert "• Anatomy" in books_gone.text


# ---------------------------------------------------------------------------
# M13 T20: books
# ---------------------------------------------------------------------------

from scr.DB.schemas.course_selection import BookMenuEntry  # noqa: E402
from scr.integrations.assistant_commands import book_scope, needs_books  # noqa: E402


@dataclass(frozen=True)
class Book:
    ref: str
    title: str
    course_key: str
    course_title: str


BOOKS = (
    Book("book-1", "Gray's Anatomy", ANATOMY, "علم التشريح"),
    Book("book-2", "Netter Atlas", ANATOMY, "علم التشريح"),
    Book("book-3", "Guyton Physiology", PHYSIOLOGY, "Physiology"),
)
BOOK_MENU = tuple(BookMenuEntry(book.ref, book.title, book.course_key) for book in BOOKS)


@pytest.mark.parametrize("text, expected", [
    ("/كتب", AssistantCommand("books")),
    ("/الكتب", AssistantCommand("books")),
    ("/books", AssistantCommand("books")),
    ("/كتب 1 3 4", AssistantCommand("book_select", (1, 3, 4))),
    ("/كتب ١، ٣", AssistantCommand("book_select", (1, 3))),
    ("/books 2", AssistantCommand("book_select", (2,))),
    ("/كتب 1 2 3 4 5 6 7 8 9 10", AssistantCommand("book_select", tuple(range(1, 11)))),
    ("/كتب أطلس", AssistantCommand("book_select", ())),
])
def test_every_spelling_of_a_book_command_parses(text: str, expected: AssistantCommand) -> None:
    assert parse_assistant_command(text) == expected


def test_book_scope_is_the_chosen_courses_or_every_offered_one() -> None:
    assert book_scope(CourseSelectionState(), OFFERED) == (ANATOMY, PHYSIOLOGY, PHARMACOLOGY)
    assert book_scope(CourseSelectionState(menu=MENU, selected=(PHYSIOLOGY,)), OFFERED) == (PHYSIOLOGY,)
    # A chosen course no longer offered falls back to every offered course.
    assert book_scope(CourseSelectionState(menu=MENU, selected=(ANATOMY,)), OFFERED[1:]) == (PHYSIOLOGY, PHARMACOLOGY)
    assert needs_books(AssistantCommand("books"), CourseSelectionState())
    assert needs_books(AssistantCommand("select", (1,), bare=True), CourseSelectionState(book_menu=BOOK_MENU, numbers_for="books"))
    assert not needs_books(AssistantCommand("select", (1,), bare=True), CourseSelectionState(menu=MENU))
    assert not needs_books(AssistantCommand("clear"), CourseSelectionState())


def test_books_lists_numbered_books_with_their_course_and_points_bare_numbers_at_them() -> None:
    turn = execute_assistant_command(AssistantCommand("books"), CourseSelectionState(menu=MENU), OFFERED, BOOKS)
    assert commands._BOOKS_HEADER in turn.text and commands._BOOKS_FOOTER in turn.text
    assert "1. Gray's Anatomy (علم التشريح)" in turn.text and "3. Guyton Physiology (Physiology)" in turn.text
    assert turn.state == CourseSelectionState(menu=MENU, book_menu=BOOK_MENU, numbers_for="books")
    # Books of one course only: no course name on each line.
    single = execute_assistant_command(AssistantCommand("books"), CourseSelectionState(), OFFERED, BOOKS[:2])
    assert "1. Gray's Anatomy\n" in single.text and "(علم التشريح)" not in single.text
    none = execute_assistant_command(AssistantCommand("books"), CourseSelectionState(), OFFERED, ())
    assert none.text == commands._NO_BOOKS and none.state.numbers_for == "courses"
    nothing = execute_assistant_command(AssistantCommand("books"), CourseSelectionState(), (), ())
    assert commands._NO_COURSES in nothing.text


def test_several_books_are_chosen_by_number_or_by_bare_numbers_after_the_list() -> None:
    listed = CourseSelectionState(menu=MENU, book_menu=BOOK_MENU, numbers_for="books")
    turn = execute_assistant_command(AssistantCommand("book_select", (3, 1)), listed, OFFERED, BOOKS)
    assert turn.state.books == ("book-3", "book-1") and turn.clear_library_binding is False
    assert commands._BOOKS_CHOSEN in turn.text and "• Guyton Physiology" in turn.text and commands._ASK in turn.text
    bare = execute_assistant_command(AssistantCommand("select", (2,), bare=True), listed, OFFERED, BOOKS)
    assert bare.state.books == ("book-2",)
    shown = execute_assistant_command(AssistantCommand("show"), turn.state, OFFERED, BOOKS)
    assert commands._SHOW_BOOKS in shown.text and "• Gray's Anatomy" in shown.text
    assert commands._SHOW_NONE not in shown.text
    marked = execute_assistant_command(AssistantCommand("books"), turn.state, OFFERED, BOOKS)
    assert "1. Gray's Anatomy (علم التشريح)  ✓" in marked.text and "2. Netter Atlas (علم التشريح)\n" in marked.text


def test_a_book_choice_needs_a_list_numbers_in_range_and_available_books() -> None:
    listed = CourseSelectionState(book_menu=BOOK_MENU, numbers_for="books")
    assert execute_assistant_command(AssistantCommand("book_select", (1,)), CourseSelectionState(), OFFERED, BOOKS).text == commands._NEED_BOOK_MENU
    usage = execute_assistant_command(AssistantCommand("book_select", ()), listed, OFFERED, BOOKS)
    assert usage.text == commands._BOOK_USAGE and usage.state is None
    out = execute_assistant_command(AssistantCommand("book_select", (2, 7)), listed, OFFERED, BOOKS)
    assert "7" in out.text and out.state is None
    gone = execute_assistant_command(AssistantCommand("book_select", (3,)), listed, OFFERED, BOOKS[:2])
    assert "«Guyton Physiology»" in gone.text and gone.state is None


def test_choosing_courses_drops_books_and_clear_drops_both() -> None:
    chosen = CourseSelectionState(menu=MENU, book_menu=BOOK_MENU, books=("book-1",), numbers_for="books")
    turn = execute_assistant_command(AssistantCommand("select", (2,)), chosen, OFFERED)
    assert turn.state.selected == (PHYSIOLOGY,) and turn.state.books == () and turn.state.numbers_for == "courses"
    assert turn.clear_library_binding is False
    cleared = execute_assistant_command(AssistantCommand("clear"), chosen, OFFERED)
    assert cleared.text == commands._CLEARED and cleared.state.books == () and cleared.clear_library_binding is True
    # /مواد points bare numbers back at the course list but keeps the chosen books.
    listed = execute_assistant_command(AssistantCommand("list"), chosen, OFFERED, BOOKS)
    assert listed.state.numbers_for == "courses" and listed.state.books == ("book-1",)


def test_a_withdrawn_book_is_dropped_and_named() -> None:
    chosen = CourseSelectionState(book_menu=BOOK_MENU, books=("book-1", "book-3"), numbers_for="books")
    shown = execute_assistant_command(AssistantCommand("show"), chosen, OFFERED, BOOKS[:2])
    assert "«Guyton Physiology»" in shown.text and shown.state.books == ("book-1",)
    assert shown.clear_library_binding is False
    last = execute_assistant_command(
        AssistantCommand("show"), CourseSelectionState(book_menu=BOOK_MENU, books=("book-3",)), OFFERED, BOOKS[:2],
    )
    assert last.state.books == () and last.clear_library_binding is True


def test_a_question_whose_book_was_withdrawn_is_not_answered() -> None:
    chosen = CourseSelectionState(book_menu=BOOK_MENU, books=("book-1", "book-3"), numbers_for="books")
    turn = unavailable_selection_turn(chosen, dropped_refs=(), over_limit=False, dropped_books=("book-3",))
    assert "«Guyton Physiology»" in turn.text and "• Gray's Anatomy" in turn.text and commands._RESEND in turn.text
    assert turn.state.books == ("book-1",) and turn.clear_library_binding is False
    alone = unavailable_selection_turn(
        CourseSelectionState(book_menu=BOOK_MENU, books=("book-3",)), dropped_refs=(), over_limit=False,
        dropped_books=("book-3",),
    )
    assert commands._DROPPED_ALL in alone.text and alone.clear_library_binding is True
    # Books dropped while courses stay chosen: the courses answer again.
    with_course = unavailable_selection_turn(
        CourseSelectionState(menu=MENU, selected=(ANATOMY,), book_menu=BOOK_MENU, books=("book-3",)),
        dropped_refs=(), over_limit=False, dropped_books=("book-3",),
    )
    assert "• علم التشريح" in with_course.text and with_course.clear_library_binding is False


def test_the_book_bounds_restate_the_native_selection_bound() -> None:
    from scr.DB.schemas.course_selection import MAX_SELECTED_BOOKS
    from scr.stores.library import management

    assert MAX_SELECTED_BOOKS == management.MAX_SELECTABLE_BOOKS == native_library._MAX_SELECTION_ITEMS


# ---------------------------------------------------------------------------
# M13 T20 review fixes
# ---------------------------------------------------------------------------


def test_nine_bare_numbers_after_the_book_list_choose_nine_books() -> None:
    """Bare numbers are parsed to the book bound, not the course bound (eight)."""
    nine = parse_assistant_command("1 2 3 4 5 6 7 8 9")
    assert nine == AssistantCommand("select", tuple(range(1, 10)), bare=True)
    books = tuple(Book(f"book-{index}", f"Book {index}", ANATOMY, "علم التشريح") for index in range(1, 11))
    listed = CourseSelectionState(
        book_menu=tuple(BookMenuEntry(book.ref, book.title, book.course_key) for book in books), numbers_for="books",
    )
    turn = execute_assistant_command(nine, listed, OFFERED, books)
    assert turn.state.books == tuple(f"book-{index}" for index in range(1, 10))
    assert commands._BOOKS_CHOSEN in turn.text
    # After the course list the same message is refused with the course bound,
    # never sent to the model as a question.
    courses = tuple(Offered(f"course/{index}", f"C{index}", (f"course/{index}",), 1) for index in range(10))
    menu = tuple(CourseMenuEntry(course.ref, course.title) for course in courses)
    refused = execute_assistant_command(nine, CourseSelectionState(menu=menu), courses)
    assert refused.state is None and "8" in refused.text


def _many_books(count: int) -> tuple[Book, ...]:
    return tuple(Book(f"book-{index:03d}", f"Book {index:03d}", ANATOMY, "علم التشريح") for index in range(count))


def test_a_chosen_book_pushed_out_of_the_cut_menu_stays_chosen() -> None:
    """More than fifty books: the menu shows fifty, but availability is not cut.

    A book published later sorts before the chosen one and pushes it past the
    fiftieth line.  The dispatcher reads the chosen books' availability
    without the cut (``still_available_books``), so ``/مادتي``, ``/مواد`` and
    ``/كتب`` keep it, and a number from the older menu still chooses it.
    """
    from scr.integrations.assistant_commands import book_refs_to_check

    everything = _many_books(60)
    old_menu = tuple(BookMenuEntry(book.ref, book.title, book.course_key) for book in everything[10:60])
    last = everything[-1]
    chosen = CourseSelectionState(book_menu=old_menu, books=(last.ref,), numbers_for="books")
    menu_now = everything[:50]  # what ``list_selectable_books`` returns now: the chosen book is cut
    assert last not in menu_now
    assert book_refs_to_check(chosen)[0] == last.ref and len(book_refs_to_check(chosen)) == 50
    still = (last,)
    for command in (AssistantCommand("show"), AssistantCommand("list"), AssistantCommand("books")):
        turn = execute_assistant_command(command, chosen, OFFERED, menu_now, still)
        assert turn.state.books == (last.ref,), command
        assert "مبقاش متاح" not in turn.text, command
        assert turn.clear_library_binding is False
    shown = execute_assistant_command(AssistantCommand("show"), chosen, OFFERED, menu_now, still)
    assert f"• {last.title}" in shown.text
    # A number of the older menu naming a book outside today's fifty.
    picked = execute_assistant_command(AssistantCommand("book_select", (50,)), chosen, OFFERED, menu_now, still)
    assert picked.state.books == (last.ref,) and commands._BOOKS_CHOSEN in picked.text
    # Mutation: without the uncut availability the book is dropped (the bug).
    dropped = execute_assistant_command(AssistantCommand("show"), chosen, OFFERED, menu_now)
    assert dropped.state.books == () and f"«{last.title}»" in dropped.text


def test_the_book_list_is_trimmed_to_fit_the_stored_document_and_numbers_match() -> None:
    """Worst-case titles and refs: the stored menu is cut, and the reply lists exactly it."""
    from scr.DB.schemas.course_selection import MAX_DOCUMENT_BYTES, MAX_REF_CHARACTERS

    wide = "𝔄" * 200  # 4 UTF-8 bytes each: an 800-byte title
    courses = tuple(
        Offered("course/" + f"{index:02d}" * 124, wide + str(index), ("course/" + f"{index:02d}" * 124,), 1)
        for index in range(40)
    )
    assert all(len(course.ref) <= MAX_REF_CHARACTERS for course in courses)
    menu = tuple(CourseMenuEntry(course.ref, course.title) for course in courses)
    listed = execute_assistant_command(AssistantCommand("list"), CourseSelectionState(), courses)
    assert listed.state.menu == menu and listed.state.fits
    books = tuple(
        Book(("b" * 250) + f"{index:05d}", wide, courses[index % 8].ref, wide) for index in range(50)
    )
    turn = execute_assistant_command(AssistantCommand("books"), listed.state, courses, books)
    stored = turn.state.canonical_json
    assert stored is not None and len(stored.encode("utf-8")) <= MAX_DOCUMENT_BYTES
    # The stale course menu went first; then the book list lost lines from its end.
    assert turn.state.menu == () and 0 < len(turn.state.book_menu) < 50
    assert turn.state.book_menu == tuple(
        BookMenuEntry(book.ref, book.title, book.course_key) for book in books[:len(turn.state.book_menu)]
    )
    numbered = [line for line in turn.text.split("\n") if line[:1].isdigit()]
    assert len(numbered) == len(turn.state.book_menu)
    assert numbered[-1].startswith(f"{len(turn.state.book_menu)}. ")
    # Choosing every listed book still fits.
    every = tuple(range(1, len(turn.state.book_menu) + 1))
    picked = execute_assistant_command(AssistantCommand("book_select", every), turn.state, courses, books)
    assert picked.state is not None and picked.state.canonical_json is not None


# --- the command index (owner, 2026-11-10) -------------------------------------

@pytest.mark.parametrize(("text", "english"), [
    ("/مساعدة", False), ("/مساعده", False), ("/أوامر", False), ("/الأوامر", False),
    ("/help", True), ("/HELP", True), ("/commands", True),
])
def test_the_index_has_arabic_and_english_names(text, english):
    assert parse_assistant_command(text) == AssistantCommand("help", english=english)


def test_the_index_names_every_command_in_both_spellings_and_changes_nothing():
    from scr.integrations.assistant_commands import HELP_INDEX, _WORDS, execute_assistant_command

    state = CourseSelectionState(selected=("course/" + "a" * 64,))
    arabic = execute_assistant_command(AssistantCommand("help"), state, ())
    english = execute_assistant_command(AssistantCommand("help", english=True), state, ())
    assert arabic.text == HELP_INDEX["ar"] and english.text == HELP_INDEX["en"]
    assert arabic.state is None and english.state is None and not arabic.clear_library_binding
    for kind in set(_WORDS.values()):
        if kind in {"book_select"}:
            continue
        spellings = [word for word, value in _WORDS.items() if value == kind]
        # Each command shows one Arabic and one English spelling in both indexes.
        for index in HELP_INDEX.values():
            assert any("/" + word in index for word in spellings if not word.isascii()), kind
            assert any("/" + word in index for word in spellings if word.isascii()), kind
