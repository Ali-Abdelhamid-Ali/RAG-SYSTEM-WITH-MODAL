"""Synthetic students for the 3500-question load test (plan 2026-11-10, phase 3.2).

The burst runs 3500 questions through the real acceptance and the real
dispatcher on production, with synthetic owners and no Raven publishing.  The
dispatcher re-proves every owner's identity with Frappe before it searches
(``fetch_fresh``, ``authorize_lms_lessons``), and a synthetic owner has no
Frappe user, so it would be refused.  This wrapper answers for synthetic
owners only:

* an owner is synthetic only when its id ends with ``@load-test.invalid``.
  ``.invalid`` is reserved by RFC 2606 and can never be a real mailbox, and no
  real authentication path (the Frappe bearer, the Raven bot's DMs) yields
  such an id;
* it is off unless ``RAVEN_LOAD_TEST_ACTORS_ENABLED=true``, which the operator
  sets only for the test window and removes after (the run book checks it);
* a synthetic owner is enrolled only in ``RAVEN_LOAD_TEST_COURSES``.

Every other owner goes to the real client unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from scr.integrations.library_access import LibraryIdentityEvidence

__all__ = ["LOAD_TEST_DOMAIN", "LoadTestIdentity", "LoadTestIdentitySettings", "is_load_test_owner"]

LOAD_TEST_DOMAIN = "@load-test.invalid"


def is_load_test_owner(owner_user_id: object) -> bool:
    return isinstance(owner_user_id, str) and owner_user_id.endswith(LOAD_TEST_DOMAIN) and len(owner_user_id) > len(LOAD_TEST_DOMAIN)


@dataclass(frozen=True, slots=True)
class LoadTestIdentitySettings:
    enabled: bool = False
    courses: frozenset[str] = frozenset()
    moderators: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if any(not is_load_test_owner(owner) for owner in self.moderators):
            raise ValueError("load-test moderators must use @load-test.invalid")
        if self.enabled and not self.courses:
            raise ValueError("RAVEN_LOAD_TEST_COURSES must name the courses the synthetic students take")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "LoadTestIdentitySettings":
        raw = (environ.get("RAVEN_LOAD_TEST_ACTORS_ENABLED") or "false").strip().lower()
        if raw not in {"true", "false"}:
            raise ValueError("RAVEN_LOAD_TEST_ACTORS_ENABLED must be true or false")
        courses = frozenset(item.strip() for item in (environ.get("RAVEN_LOAD_TEST_COURSES") or "").split(",") if item.strip())
        moderators = frozenset(item.strip() for item in (environ.get("RAVEN_LOAD_TEST_MODERATORS") or "").split(",") if item.strip())
        return cls(enabled=raw == "true", courses=courses, moderators=moderators)


class LoadTestIdentity:
    """The library identity client's three methods, synthetic owners answered locally."""

    def __init__(self, real: Any, settings: LoadTestIdentitySettings) -> None:
        self._real = real
        self._settings = settings

    def _synthetic(self, owner_user_id: str) -> bool:
        return self._settings.enabled and is_load_test_owner(owner_user_id)

    def _evidence(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return LibraryIdentityEvidence(
            owner_user_id=owner_user_id,
            enabled=True,
            roles=frozenset({"LMS Student", "Student"} | ({"Moderator"} if owner_user_id in self._settings.moderators else set())),
            program=None,
            course_source_ids=frozenset(),
            lms_course_ids=self._settings.courses,
            has_student_record=True,
        )

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self._evidence(owner_user_id) if self._synthetic(owner_user_id) else self._real.fetch(owner_user_id)

    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self._evidence(owner_user_id) if self._synthetic(owner_user_id) else self._real.fetch_fresh(owner_user_id)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        if self._synthetic(owner_user_id):
            return frozenset(lessons) if course in self._settings.courses else frozenset()
        return self._real.authorize_lms_lessons(owner_user_id=owner_user_id, course=course, lessons=lessons)

    def close(self) -> None:
        close = getattr(self._real, "close", None)
        if callable(close):
            close()
