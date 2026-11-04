"""The course menu of the mobile app (``GET /v1/assistant/courses``, 2026-11-04).

The courses a student may pick: enrolled in the LMS and with ready material
(the course's indexed books, or the student's own ready file).  ``course`` is
exactly the LMS Course ``name`` -- the value ``ask``, ``turns`` and ``files``
take -- and ``title`` is what the app shows: the operator's display title when
one was set (``PATCH /v1/admin/academic-resources/nodes/{id}``), otherwise the
LMS title the daily sync keeps current.  The app never invents either.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = ["CourseCatalog", "MobileCourse"]


@dataclass(frozen=True, slots=True)
class MobileCourse:
    """One course line as the app shows it."""

    course: str
    title: str
    chapter_count: int

    def payload(self) -> dict[str, Any]:
        return {"course": self.course, "title": self.title, "chapter_count": self.chapter_count}


@runtime_checkable
class CourseCatalog(Protocol):
    """The library's course menu for one HTTP request; errors are ``MobileRefusal``/``MobileUnavailable``."""

    async def courses(self, *, owner_user_id: str) -> tuple[MobileCourse, ...]:
        """The student's selectable courses, ordered by title."""
