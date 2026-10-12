"""Mirrors ``scr/DB/schemas/course_selection.py`` (M13, T15).

The stored course choice of one conversation: a canonical JSON document of
the menu snapshot and the chosen opaque keys, ``None`` (SQL NULL) when empty.
"""
from __future__ import annotations

import json

import pytest

from scr.DB.schemas.course_selection import (
    COURSE_SELECTION_FORMAT,
    MAX_MENU_COURSES,
    MAX_SELECTED_COURSES,
    MAX_TITLE_CHARACTERS,
    CourseMenuEntry,
    CourseSelectionState,
    display_title,
)

LMS_A = "lms-course/" + "a" * 64
LMS_B = "lms-course/" + "b" * 64


def test_an_empty_state_is_stored_as_null_and_reads_back_empty() -> None:
    assert CourseSelectionState().canonical_json is None
    assert CourseSelectionState.from_json(None) == CourseSelectionState()
    assert CourseSelectionState().empty


def test_the_document_round_trips_exactly_and_keeps_arabic_titles_readable() -> None:
    state = CourseSelectionState(
        menu=(CourseMenuEntry(LMS_A, "علم التشريح"), CourseMenuEntry(LMS_B, "Physiology")),
        selected=(LMS_B,),
    )
    stored = state.canonical_json
    assert stored is not None and "علم التشريح" in stored
    assert json.loads(stored) == {
        "format": COURSE_SELECTION_FORMAT,
        "menu": [{"ref": LMS_A, "title": "علم التشريح"}, {"ref": LMS_B, "title": "Physiology"}],
        "selected": [LMS_B],
    }
    assert CourseSelectionState.from_json(stored) == state
    assert state.title_for(LMS_A) == "علم التشريح" and state.title_for("course/x") is None


@pytest.mark.parametrize("value", [
    "not json",
    json.dumps([]),
    json.dumps({"format": "other", "menu": [], "selected": []}),
    json.dumps({"format": COURSE_SELECTION_FORMAT, "menu": [], "selected": [], "extra": 1}),
    json.dumps({"format": COURSE_SELECTION_FORMAT, "menu": [{"ref": LMS_A}], "selected": []}),
    # Not canonical: keys out of order.
    '{"selected":[],"menu":[{"ref":"%s","title":"A"}],"format":"%s"}' % (LMS_A, COURSE_SELECTION_FORMAT),
])
def test_a_malformed_or_non_canonical_document_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        CourseSelectionState.from_json(value)


def test_bounds_and_duplicates_are_refused() -> None:
    entries = tuple(CourseMenuEntry(f"course/{index}", f"Course {index}") for index in range(MAX_MENU_COURSES + 1))
    with pytest.raises(ValueError, match="too long"):
        CourseSelectionState(menu=entries)
    with pytest.raises(ValueError, match="repeats"):
        CourseSelectionState(menu=(CourseMenuEntry(LMS_A, "A"), CourseMenuEntry(LMS_A, "B")))
    with pytest.raises(ValueError, match="too many"):
        CourseSelectionState(selected=tuple(f"course/{index}" for index in range(MAX_SELECTED_COURSES + 1)))
    with pytest.raises(ValueError, match="repeat"):
        CourseSelectionState(selected=(LMS_A, LMS_A))
    for bad in ("", " padded", "line\nbreak", "x" * 256):
        with pytest.raises(ValueError):
            CourseSelectionState(selected=(bad,))


def test_titles_are_single_line_and_bounded() -> None:
    assert display_title("  Cardio\n\tlogy  ") == "Cardio logy"
    assert len(display_title("ق" * 500)) == MAX_TITLE_CHARACTERS
    with pytest.raises(ValueError):
        display_title(" \n ")
    assert CourseMenuEntry(LMS_A, "a\x00b").title == "a b"


# ---------------------------------------------------------------------------
# M13 T20: chosen books (the version-2 document)
# ---------------------------------------------------------------------------


def test_a_state_without_books_is_still_written_in_the_version_1_shape() -> None:
    from scr.DB.schemas.course_selection import COURSE_SELECTION_FORMAT_V2

    state = CourseSelectionState(menu=(CourseMenuEntry(LMS_A, "A"),), selected=(LMS_A,))
    assert json.loads(state.canonical_json)["format"] == COURSE_SELECTION_FORMAT
    assert COURSE_SELECTION_FORMAT_V2 not in state.canonical_json
    assert not state.has_book_data and state.has_menu


def test_books_round_trip_in_the_version_2_document() -> None:
    from scr.DB.schemas.course_selection import COURSE_SELECTION_FORMAT_V2, BookMenuEntry

    state = CourseSelectionState(
        menu=(CourseMenuEntry(LMS_A, "A"),),
        selected=(LMS_A,),
        book_menu=(BookMenuEntry("book-1", "أطلس القلب", LMS_A), BookMenuEntry("book-2", "Valves", LMS_A)),
        books=("book-2",),
        numbers_for="books",
    )
    stored = state.canonical_json
    assert json.loads(stored) == {
        "format": COURSE_SELECTION_FORMAT_V2,
        "menu": [{"ref": LMS_A, "title": "A"}],
        "selected": [LMS_A],
        "book_menu": [
            {"course": LMS_A, "ref": "book-1", "title": "أطلس القلب"},
            {"course": LMS_A, "ref": "book-2", "title": "Valves"},
        ],
        "books": ["book-2"],
        "numbers_for": "books",
    }
    assert CourseSelectionState.from_json(stored) == state
    assert state.book_title_for("book-1") == "أطلس القلب" and state.has_menu
    # A book list shown with nothing chosen is still state to keep.
    assert CourseSelectionState(book_menu=state.book_menu, numbers_for="books").canonical_json is not None


@pytest.mark.parametrize("payload", [
    # v1 format with v2 keys, and v2 format without them.
    {"format": COURSE_SELECTION_FORMAT, "menu": [], "selected": [], "book_menu": [], "books": [], "numbers_for": "books"},
    {"format": "assistant-course-selection-v2", "menu": [], "selected": []},
    {"format": "assistant-course-selection-v2", "menu": [], "selected": [], "book_menu": [{"ref": "b"}],
     "books": [], "numbers_for": "books"},
    {"format": "assistant-course-selection-v2", "menu": [], "selected": [], "book_menu": [],
     "books": [], "numbers_for": "chapters"},
    {"format": "assistant-course-selection-v2", "menu": [], "selected": [], "book_menu": [],
     "books": ["b", "b"], "numbers_for": "books"},
])
def test_a_malformed_version_2_document_is_refused(payload: dict) -> None:
    with pytest.raises(ValueError):
        CourseSelectionState.from_json(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True))


def test_book_bounds_are_refused_and_a_full_document_fits_the_column() -> None:
    from scr.DB.schemas.course_selection import (
        MAX_DOCUMENT_BYTES,
        MAX_MENU_BOOKS,
        MAX_SELECTED_BOOKS,
        BookMenuEntry,
    )

    with pytest.raises(ValueError, match="too many selected books"):
        CourseSelectionState(books=tuple(f"book-{index}" for index in range(MAX_SELECTED_BOOKS + 1)))
    with pytest.raises(ValueError, match="book menu is too long"):
        CourseSelectionState(book_menu=tuple(BookMenuEntry(f"b{i}", "T", LMS_A) for i in range(MAX_MENU_BOOKS + 1)))
    # Forty courses and fifty books with the longest Arabic titles still fit.
    largest = CourseSelectionState(
        menu=tuple(CourseMenuEntry("lms-course/" + f"{index:064x}", "ق" * 500) for index in range(MAX_MENU_COURSES)),
        selected=tuple("lms-course/" + f"{index:064x}" for index in range(MAX_SELECTED_COURSES)),
        book_menu=tuple(
            BookMenuEntry(f"{index:08x}-0000-0000-0000-000000000000", "ك" * 500, "lms-course/" + "f" * 64)
            for index in range(MAX_MENU_BOOKS)
        ),
        books=tuple(f"{index:08x}-0000-0000-0000-000000000000" for index in range(MAX_SELECTED_BOOKS)),
        numbers_for="books",
    )
    assert len(largest.canonical_json.encode("utf-8")) <= MAX_DOCUMENT_BYTES < 65_535
