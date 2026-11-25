"""Student identity and LMS enrolments over the standard REST API (WS1).

The REST source of what the deleted bridge's identity method asserted: is the
user enabled, which roles it holds, and which ``LMS Course`` it is enrolled
in (``LMS Enrollment``).  It reads with the read-only service account.

The answer is raven-owned (``FrappeStudentFacts``); the composition root maps
it onto the library slice's ``LibraryIdentityEvidence``
(``frappe_rest/composition.py``), so this module imports no business slice.

``has_student_record`` (WS2): only when the composition root asks for it
(``RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true``) the directory also reads the
Education ``Student`` linked to the user with the service account.  An
enabled row is ``True``, no row or a disabled one is ``False``.  When the
service user may not read ``Student`` (403) or the doctype is missing (404),
the read fails closed (``StudentDirectoryDenied``) and logs one clear error
naming the missing permission, never the user.  Otherwise it stays ``None``.

Only a complete, well-shaped answer is cached, for
``FRAPPE_REST_IDENTITY_CACHE_SECONDS`` on a monotonic clock, in a bounded
LRU.  A denial or an outage is never cached.  ``fetch_fresh`` and
``authorize_lms_lessons`` always read live.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Any, Generic, TypeVar

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.parsing import FrappeValueError, frappe_bool, required_name

__all__ = [
    "FrappeRestStudentDirectory",
    "FrappeStudentFacts",
    "StudentDirectoryDenied",
    "StudentDirectoryError",
    "StudentDirectoryUnavailable",
    "TtlCache",
]

LOGGER = logging.getLogger("rag.raven.frappe_rest")

_MAX_ROLES = 64
# Frappe's own page bound in ``FrappeRestClient.list_documents``.
_MAX_COURSES = 500
_MAX_LESSONS = 100

_K = TypeVar("_K")
_V = TypeVar("_V")


class StudentDirectoryError(RuntimeError):
    """Base error; fixed text, never a user id or a response body."""


class StudentDirectoryDenied(StudentDirectoryError):
    """Frappe refused or does not know the user (an authorization answer)."""


class StudentDirectoryUnavailable(StudentDirectoryError):
    """The identity could not be resolved now (outage, or an invalid answer)."""


@dataclass(frozen=True, slots=True)
class FrappeStudentFacts:
    """Exactly what Frappe asserted about one user."""

    user_id: str
    enabled: bool
    roles: frozenset[str]
    lms_course_ids: frozenset[str]
    #: ``None`` unless the directory was asked to read Education ``Student``.
    has_student_record: bool | None = None
    #: B10 (release 2026-11-08): the ``User``'s ``creation`` exactly as Frappe
    #: returns it: a user deleted and created again under the same e-mail is
    #: another account.  ``None`` when Frappe returns no creation time.  The
    #: library turns it into the account epoch (``identity_epoch_digest``).
    account_created: str | None = None


class TtlCache(Generic[_K, _V]):
    """Bounded, monotonic, positive-only TTL cache (thread-safe)."""

    def __init__(self, *, ttl_seconds: float, max_entries: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = max(float(ttl_seconds), 0.0)
        self._max = max(int(max_entries), 1)
        self._clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[_K, tuple[float, _V]] = OrderedDict()

    def get(self, key: _K) -> _V | None:
        if self._ttl <= 0.0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= self._clock():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, key: _K, value: _V) -> None:
        if self._ttl <= 0.0:
            return
        with self._lock:
            self._entries[key] = (self._clock() + self._ttl, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)


@contextmanager
def _as_directory_errors() -> Iterator[None]:
    try:
        yield
    except (FrappeAuthError, FrappePermissionDenied) as error:
        # Our service account's key was refused (401) or it lacks a read
        # permission (403): a deployment problem, never this student's
        # denial (2026-11-03: a placeholder key answered "not enrolled").
        LOGGER.error(
            "frappe_rest_service_account_refused status=%s (check FRAPPE_REST_SERVICE_KEY_FILE and the service "
            "user's roles: LMS Enrollment, LMS Course, Course Lesson, User, Student)",
            getattr(error, "status", None),
        )
        raise StudentDirectoryUnavailable("Frappe refused the service account") from None
    except FrappeNotFound:
        raise StudentDirectoryDenied("Frappe refused the identity read") from None
    except FrappeUnavailable:
        raise StudentDirectoryUnavailable("Frappe is unavailable") from None
    except (FrappeRestError, FrappeValueError, ValueError, TypeError, KeyError):
        raise StudentDirectoryUnavailable("Frappe returned invalid identity evidence") from None


class FrappeRestStudentDirectory:
    """``fetch`` / ``fetch_fresh`` / ``authorize_lms_lessons`` over REST."""

    def __init__(
        self,
        client: FrappeRestClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        student_record_required: bool = False,
    ) -> None:
        if not isinstance(student_record_required, bool):
            raise TypeError("student_record_required must be a bool")
        self._client = client
        self._student_record_required = student_record_required
        settings = client.settings
        self._cache: TtlCache[str, FrappeStudentFacts] = TtlCache(
            ttl_seconds=settings.identity_cache_seconds,
            max_entries=settings.identity_cache_entries,
            clock=clock,
        )

        fresh_seconds = getattr(settings, "fresh_identity_seconds", 0.0)
        # Plan 2026-11-10: the short "fresh" window -- see the setting.  A
        # denial or an outage is never stored (only a complete answer is put).
        self._fresh: TtlCache[str, FrappeStudentFacts] | None = (
            TtlCache(ttl_seconds=fresh_seconds, max_entries=settings.identity_cache_entries, clock=clock)
            if fresh_seconds > 0 else None
        )
        self._fresh_lessons: TtlCache[tuple[str, str, tuple[str, ...]], frozenset[str]] | None = (
            TtlCache(ttl_seconds=fresh_seconds, max_entries=settings.identity_cache_entries, clock=clock)
            if fresh_seconds > 0 else None
        )

    def close(self) -> None:
        self._client.close()

    def fetch(self, user_id: str) -> FrappeStudentFacts:
        cached = self._cache.get(user_id)
        if cached is not None:
            return cached
        facts = self.fetch_fresh(user_id)
        self._cache.put(user_id, facts)
        return facts

    def fetch_fresh(self, user_id: str) -> FrappeStudentFacts:
        if self._fresh is not None:
            recent = self._fresh.get(user_id)
            if recent is not None:
                return recent
        facts = self._read_live(user_id)
        if self._fresh is not None:
            self._fresh.put(user_id, facts)
        return facts

    def _read_live(self, user_id: str) -> FrappeStudentFacts:
        with _as_directory_errors():
            user = required_name(user_id)
            document = self._client.get_user(user)
            if document.get("name") != user:
                raise StudentDirectoryUnavailable("Frappe returned another user")
            roles = _roles(document.get("roles"))
            enrollments = self._client.list_enrollments(user, limit=_MAX_COURSES)
            if len(enrollments) >= _MAX_COURSES:
                # A full page may be truncated; a partial course list is never granted.
                raise StudentDirectoryUnavailable("too many LMS enrolments to prove completeness")
            courses = frozenset(required_name(row.get("course")) for row in enrollments)
            return FrappeStudentFacts(
                user_id=user,
                enabled=frappe_bool(document.get("enabled")),
                roles=roles,
                lms_course_ids=courses,
                has_student_record=self._student_record(user) if self._student_record_required else None,
                account_created=user_account_created(document.get("creation")),
            )

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        """Live (within the fresh window): the lessons of a published course this user is enrolled in."""

        key = (owner_user_id, course, lessons)
        if self._fresh_lessons is not None and isinstance(lessons, tuple):
            recent = self._fresh_lessons.get(key)
            if recent is not None:
                return recent
        found = self._authorize_lessons_live(owner_user_id=owner_user_id, course=course, lessons=lessons)
        if self._fresh_lessons is not None:
            self._fresh_lessons.put(key, found)
        return found

    def authorize_lms_lessons_fresh(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        """Read current lesson access without the short-lived authorization cache."""
        return self._authorize_lessons_live(owner_user_id=owner_user_id, course=course, lessons=lessons)

    def _authorize_lessons_live(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        if (
            not isinstance(lessons, tuple)
            or not 1 <= len(lessons) <= _MAX_LESSONS
            or tuple(sorted(set(lessons))) != lessons
        ):
            raise StudentDirectoryUnavailable("LMS lesson request is invalid")
        with _as_directory_errors():
            user = required_name(owner_user_id)
            wanted = tuple(required_name(lesson) for lesson in lessons)
            name = required_name(course)
            if not self._client.list_enrollments(user, course=name, limit=1):
                return frozenset()
            if not frappe_bool(self._client.get_course(name).get("published", 0)):
                return frozenset()
            rows = self._client.list_course_lessons(name, names=wanted, limit=len(wanted))
            found = {required_name(row.get("name")) for row in rows if row.get("course") == name}
            return frozenset(found & set(wanted))


    def _student_record(self, user: str) -> bool:
        """Whether an enabled Education ``Student`` is linked to ``user``."""

        try:
            rows = self._client.list_student_records(user, limit=2)
        except (FrappePermissionDenied, FrappeNotFound) as error:
            LOGGER.error(
                "frappe_rest_student_record_unreadable status=%s: the service user cannot read the Student "
                "doctype, so RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true denies every student; grant it read "
                "on Student or set the variable to false",
                error.status,
            )
            raise StudentDirectoryDenied("Frappe refused the Student record read") from None
        if len(rows) > 1:
            raise StudentDirectoryUnavailable("more than one Student record names this user")
        return bool(rows) and frappe_bool(rows[0].get("enabled", 0))


def user_account_created(creation: Any) -> str | None:
    """A ``User`` document's creation time as the account's identity (B10); ``None`` when absent."""

    if not isinstance(creation, str) or not creation.strip():
        return None
    return creation.strip()


def _roles(value: Any) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > _MAX_ROLES:
        raise FrappeValueError("Frappe user roles are invalid")
    roles = set()
    for row in value:
        role = row.get("role") if isinstance(row, dict) else None
        roles.add(required_name(role))
    return frozenset(roles)
