"""A student's own course files over the mobile API (``answering``, 2026-11-03).

* ``POST   /v1/assistant/files``            -- upload 1..``max_files_per_upload`` files to a course
* ``GET    /v1/assistant/files?course=``    -- my files in a course, newest first, with their status
* ``DELETE /v1/assistant/files/{file_id}``  -- delete one of my files

The student is the bearer's (``routes._authenticated``), never a body field.
An upload checks the live enrolment first (403), then checks every file
against the library's own rules (``StudentFileGateway.validate``) before it
stages any (plan 1.3, 2026-11-10): one refused file is a 417 with nothing
staged.  Only then does each file, one at a time, go to the library's own
private-upload path (``StudentFileGateway.stage``, wired in ``composition.py``
over ``library_api.StudentFiles``): the same type, size and idempotency checks
and the same index queue as every other private file, so a ready file is
searched in the student's whole-course questions.  Each file's idempotency key
is ``mobile-<request_id>-<index>``, so a retried upload never indexes a file
twice; the same ``request_id`` with different files is a 417 of its own.
Answers use the ``eye_college`` envelope.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

import anyio

from scr.integrations.assistant_mobile.contract import envelope, iso_with_offset
from scr.integrations.assistant_mobile.service import EnrollmentReader, MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.shared.lms_access import native_lms_name
from scr.shared.student_file import StudentFileStatus

__all__ = ["MobileFile", "MobileFiles", "StudentFileGateway", "UploadedFile", "upload_idempotency_key"]

MAX_FILE_LIST_LIMIT = 50
DEFAULT_FILE_LIST_LIMIT = 20


@dataclass(frozen=True, slots=True)
class MobileFile:
    """One file as the app shows it; missing facts are ``None``, never guessed."""

    file_id: str
    filename: str
    content_type: str | None
    size_bytes: int | None
    status: StudentFileStatus
    created_at: datetime

    def payload(self, zone: tzinfo) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "status": self.status,
            "created_at": iso_with_offset(self.created_at, zone),
        }


@dataclass(frozen=True, slots=True)
class UploadedFile:
    """One file of an upload request as it arrived: the client's name and type, and its bytes."""

    filename: str | None
    content_type: str | None
    content: bytes


@runtime_checkable
class StudentFileGateway(Protocol):
    """The library's private-file path for one HTTP request; errors are ``MobileRefusal``/``MobileUnavailable``."""

    async def validate(self, *, filename: str, content_type: str | None, content: bytes) -> None:
        """The library's file checks with no write; a refused file is ``MobileRefusal(417)``."""

    async def stage(
        self, *, owner_user_id: str, course: str, filename: str, content_type: str | None, content: bytes,
        idempotency_key: str,
    ) -> MobileFile: ...

    async def page(
        self, *, owner_user_id: str, course: str, limit: int, before: str | None
    ) -> tuple[list[MobileFile], str | None]: ...

    async def delete(self, *, owner_user_id: str, file_id: str) -> None: ...


def upload_idempotency_key(request_id: UUID, index: int) -> str:
    """The library idempotency key of the ``index``-th file of one upload request."""

    return f"mobile-{request_id}-{index}"


@dataclass
class MobileFiles:
    settings: AssistantMobileSettings
    enrollments: EnrollmentReader
    #: One ``StudentFileGateway`` per HTTP request (it reads the request's library runtime).
    gateway_factory: Callable[[Any], StudentFileGateway]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def gateway(self, request: Any) -> StudentFileGateway:
        if not self.settings.files_enabled:
            raise MobileUnavailable("student files are switched off", reason="files_disabled")
        return self.gateway_factory(request)

    # -- POST /v1/assistant/files ------------------------------------------

    async def begin_upload(self, owner_user_id: str, *, course: Any, request_id: Any, count: int) -> tuple[str, UUID]:
        """The checked ``(course, request_id)`` of an upload, before any file byte is read."""

        if not 1 <= count <= self.settings.max_files_per_upload:
            raise MobileRefusal(417, f"Send 1 to {self.settings.max_files_per_upload} files.", reason="invalid_file_count")
        checked_course = _course(course)
        checked_request = _uuid4(request_id)
        enrolled = await anyio.to_thread.run_sync(
            lambda: self.enrollments.is_enrolled(owner_user_id=owner_user_id, course=checked_course)
        )
        if not enrolled:
            raise MobileRefusal(403, "You are not enrolled in this course.", reason="not_enrolled")
        return checked_course, checked_request

    async def upload(
        self, owner_user_id: str, *, gateway: StudentFileGateway, course: str, request_id: UUID,
        files: Sequence[UploadedFile],
    ) -> list[MobileFile]:
        """Check every file, then stage them in order; a refused file stages none (plan 1.3)."""

        for item in files:
            if not item.filename:
                raise MobileRefusal(417, "Every file needs a file name.", reason="file_name_missing")
            await gateway.validate(filename=item.filename, content_type=item.content_type, content=item.content)
        return [
            await gateway.stage(
                owner_user_id=owner_user_id, course=course, filename=item.filename or "",
                content_type=item.content_type, content=item.content,
                idempotency_key=upload_idempotency_key(request_id, index),
            )
            for index, item in enumerate(files)
        ]

    def uploaded(self, *, course: str, request_id: UUID, files: list[MobileFile]) -> dict[str, Any]:
        data = {
            "course": course,
            "request_id": str(request_id),
            "files": [item.payload(self.settings.zone) for item in files],
        }
        return envelope(data, now=self.clock(), zone=self.settings.zone)

    # -- GET /v1/assistant/files -------------------------------------------

    async def page(
        self, owner_user_id: str, *, gateway: StudentFileGateway, course: Any, limit: str | None, before: str | None
    ) -> dict[str, Any]:
        checked_course = _course(course)
        size = DEFAULT_FILE_LIST_LIMIT
        if limit is not None:
            if not limit.isdigit() or not 1 <= int(limit) <= MAX_FILE_LIST_LIMIT:
                raise MobileRefusal(417, f"limit must be between 1 and {MAX_FILE_LIST_LIMIT}.", reason="invalid_limit")
            size = int(limit)
        files, next_before = await gateway.page(
            owner_user_id=owner_user_id, course=checked_course, limit=size, before=before or None
        )
        data = {
            "files": [item.payload(self.settings.zone) for item in files],
            "course": checked_course,
            "limit": size,
            "before": before or None,
            "next_before": next_before,
        }
        return envelope(data, now=self.clock(), zone=self.settings.zone)

    # -- DELETE /v1/assistant/files/{file_id} --------------------------------

    async def delete(self, owner_user_id: str, *, gateway: StudentFileGateway, file_id: str) -> dict[str, Any]:
        try:
            UUID(file_id)
        except (TypeError, ValueError, AttributeError):
            raise MobileRefusal(404, "File not found.", reason="invalid_file_id") from None
        await gateway.delete(owner_user_id=owner_user_id, file_id=file_id)
        return envelope({"file_id": file_id, "status": "deleting"}, now=self.clock(), zone=self.settings.zone)


def _course(value: Any) -> str:
    try:
        return native_lms_name(value)
    except ValueError:
        raise MobileRefusal(417, "course is invalid.", reason="invalid_course") from None


def _uuid4(value: Any) -> UUID:
    try:
        parsed = UUID(str(value))
    except (TypeError, ValueError):
        raise MobileRefusal(417, "Invalid request_id.", reason="invalid_request_id") from None
    if parsed.version != 4:
        raise MobileRefusal(417, "Invalid request_id.", reason="invalid_request_id")
    return parsed
