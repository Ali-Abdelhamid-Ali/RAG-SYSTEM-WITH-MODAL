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
