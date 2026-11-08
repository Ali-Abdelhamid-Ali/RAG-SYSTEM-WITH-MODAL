"""The course outline a whole-course question is answered from (plan 2026-11-08 A7/G7b).

The port is owned by its consumer, the dispatcher's whole-course route
(CLAUDE.md §11.2); the library integration provides the adapter. Keeping the
value types and the port here lets both import them at module level without a
cross-slice import.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

__all__ = ["CourseOutline", "CourseOutlineChapter", "CourseOutlinePort"]


@dataclass(frozen=True, slots=True)
class CourseOutlineChapter:
    """One chapter of a course outline and the titles of its readable lessons, in LMS order."""

    title: str
    lessons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CourseOutline:
    """The outline of one chosen course: what a whole-course question is answered from."""

    course_title: str
    chapters: tuple[CourseOutlineChapter, ...]


@runtime_checkable
class CourseOutlinePort(Protocol):
    """The chapters and lessons of the chosen courses a student may read.

    An adapter reads the library's course tree (``rag_library_nodes``) and keeps
    only the lessons ``StudentIdentityPort.authorize_lms_lessons`` allows, live;
    a course the student cannot pick lists nothing. It never reads a lesson's
    text: an outline answer cites no source.
    """

    def course_outline(self, *, owner_user_id: str, course_refs: tuple[str, ...]) -> tuple[CourseOutline, ...]:
        ...
