"""The course menu of the mobile app (``GET /v1/assistant/courses``, 2026-11-04).

The courses a student may pick: enrolled in the LMS and with ready material
(the course's indexed books, or the student's own ready file).  ``course`` is
exactly the LMS Course ``name`` -- the value ``ask``, ``turns`` and ``files``
take -- and ``title`` is what the app shows: the operator's display title when
one was set (``PATCH /v1/admin/academic-resources/nodes/{id}``), otherwise the
LMS title the daily sync keeps current.  The app never invents either.

``GET /v1/assistant/courses/{course}/lessons`` (2026-11-04) lists one such
course's chapters and lessons the same way: ``lesson`` is the LMS
``Course Lesson`` name that ``ask``'s ``lessons`` takes, so every name the app
sends comes from this service, and is exactly the name the index holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = ["CourseCatalog", "MobileChapter", "MobileCourse", "MobileLesson"]


@dataclass(frozen=True, slots=True)
class MobileCourse:
    """One course line as the app shows it."""

    course: str
    title: str
    chapter_count: int

    def payload(self) -> dict[str, Any]:
        return {"course": self.course, "title": self.title, "chapter_count": self.chapter_count}


@dataclass(frozen=True, slots=True)
class MobileLesson:
    """One lesson as the app lists it; ``lesson`` is the value ``lessons`` in ``ask`` takes."""

    lesson: str
    title: str
    lesson_number: int | None
    has_material: bool

    def payload(self) -> dict[str, Any]:
        return {"lesson": self.lesson, "title": self.title, "lesson_number": self.lesson_number,
                "has_material": self.has_material}


@dataclass(frozen=True, slots=True)
class MobileChapter:
    chapter: str
    title: str
    chapter_number: int | None
    lessons: tuple[MobileLesson, ...]

    def payload(self) -> dict[str, Any]:
        return {"chapter": self.chapter, "title": self.title, "chapter_number": self.chapter_number,
                "lessons": [lesson.payload() for lesson in self.lessons]}


@runtime_checkable
class CourseCatalog(Protocol):
    """The library's course menu for one HTTP request; errors are ``MobileRefusal``/``MobileUnavailable``."""

    async def courses(self, *, owner_user_id: str) -> tuple[MobileCourse, ...]:
        """The student's selectable courses, ordered by title."""

    async def lessons(self, *, owner_user_id: str, course: str) -> tuple[MobileChapter, ...]:
        """One selectable course's chapters and lessons in LMS order; 404 for any other course."""
