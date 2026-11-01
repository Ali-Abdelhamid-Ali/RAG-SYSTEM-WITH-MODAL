"""A local-only identity source: who a test user is, read from a JSON file.

``LIBRARY_IDENTITY_SOURCE=dev_static`` lets the backend run on a developer's
machine with no Frappe at all (the owner's decision of 2026-11-01): the
library asks ``StudentIdentityPort`` who a user is and which courses they are
enrolled in, and this adapter answers from ``LIBRARY_DEV_IDENTITY_FILE``
instead of Frappe REST.  It returns the same ``LibraryIdentityEvidence`` the
REST adapter returns, so nothing downstream changes.

It is refused unless ``RAVEN_SERVICE_AUTH_ENVIRONMENT`` is ``isolated`` or
``development`` (absent means production), so it can never answer for a real
deployment.  The default source is ``frappe_rest``.

File shape (``DevIdentityFile``)::

    {"users": {"student01@example.com": {"enabled": true,
                                          "roles": ["Student", "LMS Student"],
                                          "has_student_record": true,
                                          "lms_courses": ["LMS-COURSE-ANATOMY"]}}}
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scr.integrations.library_access import (
    LibraryIdentityDenied,
    LibraryIdentityEvidence,
    LibraryIdentityUnavailable,
)

__all__ = [
    "DevIdentityFile",
    "DevIdentitySettingsError",
    "LibraryIdentitySource",
    "LibraryIdentitySourceSettings",
    "StaticStudentIdentity",
]

LOGGER = logging.getLogger(__name__)

LibraryIdentitySource = Literal["frappe_rest", "dev_static"]
LIBRARY_IDENTITY_SOURCES: tuple[str, ...] = get_args(LibraryIdentitySource)
DEFAULT_LIBRARY_IDENTITY_SOURCE: LibraryIdentitySource = "frappe_rest"
#: The environments ``documentation_urls`` and the development service-auth
#: mode already treat as non-production (``scr/integrations/service_auth.py``).
DEV_ENVIRONMENTS = frozenset({"isolated", "development"})

ENV_SOURCE = "LIBRARY_IDENTITY_SOURCE"
ENV_FILE = "LIBRARY_DEV_IDENTITY_FILE"
ENV_ENVIRONMENT = "RAVEN_SERVICE_AUTH_ENVIRONMENT"
MAX_FILE_BYTES = 1_000_000
MAX_USERS = 500


class DevIdentitySettingsError(ValueError):
    """The identity source setting is refused."""


@dataclass(frozen=True, slots=True)
class LibraryIdentitySourceSettings:
    """Where the library's ``StudentIdentityPort`` reads from."""

    source: LibraryIdentitySource = DEFAULT_LIBRARY_IDENTITY_SOURCE
    file: Path | None = None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LibraryIdentitySourceSettings":
        env = os.environ if environ is None else environ
        raw = env.get(ENV_SOURCE, "").strip()
        if not raw:
            return cls()
        if raw not in LIBRARY_IDENTITY_SOURCES:
            raise DevIdentitySettingsError(f"{ENV_SOURCE} must be one of {', '.join(LIBRARY_IDENTITY_SOURCES)}")
        if raw == "frappe_rest":
            return cls()
        environment = env.get(ENV_ENVIRONMENT, "production").strip().lower()
        if environment not in DEV_ENVIRONMENTS:
            raise DevIdentitySettingsError(
                f"{ENV_SOURCE}=dev_static is refused outside {ENV_ENVIRONMENT}=isolated|development"
            )
        path_value = env.get(ENV_FILE, "").strip()
        path = Path(path_value)
        if not path_value or not path.is_absolute():
            raise DevIdentitySettingsError(f"{ENV_FILE} must be an absolute file path with dev_static")
        return cls(source="dev_static", file=path)


class DevIdentityUser(BaseModel):
    """One test user, in the words ``LibraryIdentityEvidence`` uses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    roles: tuple[str, ...] = ()
    has_student_record: bool | None = None
    lms_courses: tuple[str, ...] = ()
    program: str | None = None
    course_source_ids: tuple[str, ...] = ()


class DevIdentityFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    users: dict[str, DevIdentityUser] = Field(min_length=1, max_length=MAX_USERS)


def load_dev_identity_file(path: Path) -> DevIdentityFile:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise DevIdentitySettingsError(f"{ENV_FILE} is too large")
        raw = path.read_text(encoding="utf-8")
    except OSError:
        raise DevIdentitySettingsError(f"{ENV_FILE} is not readable") from None
    try:
        return DevIdentityFile.model_validate_json(raw)
    except ValidationError as error:
        raise DevIdentitySettingsError(f"{ENV_FILE} does not match the expected shape: {error}") from None


class StaticStudentIdentity:
    """``StudentIdentityPort`` answered from the dev file (read once at startup).

    An unknown user is denied, exactly as Frappe denies a user it does not
    know.  Every lesson of a course in the user's ``lms_courses`` is readable;
    the file has no notion of an unpublished course.
    """

    def __init__(self, identities: DevIdentityFile) -> None:
        self._users = dict(identities.users)
        LOGGER.warning(
            "library_identity_source=dev_static users=%d: identities come from a local file, never from Frappe",
            len(self._users),
        )

    @classmethod
    def from_settings(cls, settings: LibraryIdentitySourceSettings) -> "StaticStudentIdentity":
        if settings.source != "dev_static" or settings.file is None:
            raise DevIdentitySettingsError("StaticStudentIdentity needs the dev_static source and its file")
        return cls(load_dev_identity_file(settings.file))

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        user = self._user(owner_user_id)
        return LibraryIdentityEvidence(
            owner_user_id=owner_user_id,
            enabled=user.enabled,
            roles=frozenset(user.roles),
            program=user.program,
            course_source_ids=frozenset(user.course_source_ids),
            lms_course_ids=frozenset(user.lms_courses),
            has_student_record=user.has_student_record,
        )

    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self.fetch(owner_user_id)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        if not isinstance(lessons, tuple) or not lessons:
            raise LibraryIdentityUnavailable("LMS lesson request is invalid")
        if course not in self._user(owner_user_id).lms_courses:
            return frozenset()
        return frozenset(lessons)

    def close(self) -> None:
        return None

    def _user(self, owner_user_id: str) -> DevIdentityUser:
        user = self._users.get(owner_user_id)
        if user is None:
            raise LibraryIdentityDenied("library identity evidence was refused")
        return user
