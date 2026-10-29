"""Bounded native LMS identifiers shared by retrieval and durable delivery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
import json
import re
from hashlib import sha256
from urllib.parse import quote

# This leaf mirrors the native LmsName wire primitive. Equality tests pin it
# to integrations.lms_contract without importing application or storage code.
_LMS_NAME_LIMIT = 140
_CONTROL = r"\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
_TEXT_PATTERN = rf"^[^\s{_CONTROL}](?:[^{_CONTROL}]*[^\s{_CONTROL}])?$"

LMS_ACCESS_CONTRACT = "lms-access-v1"
MAX_LMS_PROVENANCE_BYTES = 16_384
LMS_LESSON_AUTHORIZATION_PATH = "/api/method/raven_chat_bridge.lms_access.authorize_lms_lessons"


def native_lms_name(value: object) -> str:
    """Exactly the native reader's <=140-character LMS name contract."""
    if (not isinstance(value, str) or len(value) > _LMS_NAME_LIMIT
            or re.fullmatch(_TEXT_PATTERN, value) is None
            or any(0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError("native LMS identifier is invalid")
    return value


@dataclass(frozen=True, slots=True)
class LmsSourceLessons:
    course: str
    lessons: tuple[str, ...]

    def __post_init__(self) -> None:
        native_lms_name(self.course)
        if not isinstance(self.lessons, tuple) or any(not isinstance(lesson, str) for lesson in self.lessons):
            raise ValueError("native LMS lessons are invalid")
        if (not isinstance(self.lessons, tuple) or not 1 <= len(self.lessons) <= 100
                or tuple(sorted(set(self.lessons))) != self.lessons):
            raise ValueError("native LMS lessons are invalid")
        for lesson in self.lessons:
            native_lms_name(lesson)


def lms_groups_payload(groups: tuple[LmsSourceLessons, ...]) -> list[dict[str, object]]:
    if (not isinstance(groups, tuple) or len(groups) > 8
            or any(not isinstance(group, LmsSourceLessons) for group in groups)
            or tuple(group.course for group in groups) != tuple(sorted({group.course for group in groups}))):
        raise ValueError("native LMS source groups are invalid")
    payload = [{"course": group.course, "lessons": list(group.lessons)} for group in groups]
    if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_LMS_PROVENANCE_BYTES:
        raise ValueError("native LMS source provenance exceeds its byte budget")
    return payload


def parse_lms_groups(value: object) -> tuple[LmsSourceLessons, ...]:
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("native LMS source groups are invalid")
    groups = []
    for group in value:
        if (not isinstance(group, dict) or set(group) != {"course", "lessons"}
                or not isinstance(group["lessons"], list)):
            raise ValueError("native LMS source group is invalid")
        groups.append(LmsSourceLessons(group["course"], tuple(group["lessons"])))
    result = tuple(groups)
    lms_groups_payload(result)
    return result


def lms_groups_from_sources(sources: Iterable[object]) -> tuple[LmsSourceLessons, ...]:
    grouped: dict[str, set[str]] = {}
    for source in sources:
        # Private uploads retain their ordinary owner/course authorization.
        if getattr(source, "scope", None) == "private":
            continue
        course = getattr(source, "native_lms_course_id", None)
        lesson = getattr(source, "native_lms_lesson_id", None)
        native = str(getattr(source, "course_ref", "")).startswith("lms-course/")
        if native or course is not None or lesson is not None:
            course = native_lms_name(course)
            lesson = native_lms_name(lesson)
            if native:
                # Same stable hash recipe as the library contract; this
                # comparison requires no import back into the storage layer.
                expected = "lms-course/" + sha256(quote(course, safe="").encode("utf-8")).hexdigest()
                if expected != source.course_ref:
                    raise ValueError("native LMS course provenance conflicts")
            grouped.setdefault(course, set()).add(lesson)
    result = tuple(LmsSourceLessons(course, tuple(sorted(lessons))) for course, lessons in sorted(grouped.items()))
    lms_groups_payload(result)
    return result
