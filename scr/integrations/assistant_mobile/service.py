"""The mobile assistant use case (WS3): ask, read one turn, list turns.

No RAG logic of its own.  A question becomes an ordinary native answer job:
the course (and lesson) become the same ``library_selection`` the Raven path
builds (``SelectionResolver``), the job is written by the same acceptance use
case and queue (``JobAcceptor`` over ``RavenNativeJobLifecycle.
accept_verified_source``), and the dispatcher answers it like any other.  This
module only adds what the ``eye_college`` contract needs around that:

* **Identity** from the bearer token only (``BearerIdentityVerifier``, P7):
  a ``StudentPrincipal`` whose ``sub`` is the student; too many failed
  checks from one client address is 429.
* **Enrolment**: the course must be one of the student's ``LMS Enrollment``
  rows (``EnrollmentReader``), else 403.
* **Idempotency**: one turn per ``(student, request_id)``
  (``rag_mobile_assistant_turns``); the job id is deterministic in the
  student, the course and the ``request_id``, so a replay finds the same
  turn and never sends a second question to the model.  A replay that
  changes the course, lesson, mode or question is refused (417).  A turn
  whose job was never written (the process stopped in between) is accepted
  again on replay.
* **Rate limit**: at most ``rate_limit_per_window`` new turns per student per
  ``rate_window_seconds`` (counted in the table, so every API replica agrees),
  else 429.  A replay is not a new turn.
* **The wait**: ``ask`` re-reads the job every ``poll_interval_seconds`` with
  ``anyio.sleep`` -- no worker thread is held between reads -- for at most
  ``sync_wait_seconds``; then it answers ``request_in_progress`` with the
  same ``request_id`` and the app polls ``GET /v1/assistant/turns/{id}``.

Errors leave as ``MobileRefusal`` (a Frappe-shaped HTTP error) or
``MobileUnavailable`` (503, retry later); the route renders both.

Slice (review-fix-a): ``answering``.  Every dependency outside it is a port
this module owns -- ``TokenIdentity`` (the bearer check, ``raven``),
``EnrollmentReader``, ``SelectionResolver`` (``library``), ``JobAcceptor``,
``SourceFactory`` (the ``raven`` source adapter), ``TurnCitationReader``
(``retrieval`` + ``library``) and ``answer_text`` (the stored answer's sources
block, ``library``) -- and ``composition.py`` wires the adapters.  Each port
raises only ``MobileRefusal`` / ``MobileUnavailable``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

import anyio
from pydantic import ValidationError

from scr.integrations.assistant_commands import parse_assistant_command
from scr.integrations.assistant_mobile.courses import CourseCatalog
from scr.integrations.assistant_mobile.contract import (
    AssistantAskRequest,
    MobileCitation,
    TurnView,
    envelope,
    status_for_job,
    turn_payload,
)
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import MobileTurnStore, TurnCitationRow, TurnExists, TurnJob, TurnRecord
from scr.integrations.raven_job_contract import canonical_question_digest, deterministic_job_id
from scr.shared.lms_access import native_lms_name
from scr.shared.mobile_channel import mobile_channel_id, mobile_message_id
from scr.shared.student_principal import StudentPrincipal

__all__ = [
    "AssistantMobileService",
    "EnrollmentReader",
    "JobAcceptor",
    "MAX_LIST_LIMIT",
    "MobileRefusal",
    "MobileUnavailable",
    "QuestionImageStager",
    "SelectionResolver",
    "SourceFactory",
    "TokenIdentity",
    "TurnCitationReader",
]

MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
_ANSWER_STATUSES = frozenset({"answered", "no_sources"})


class MobileRefusal(Exception):
    """A Frappe-shaped HTTP error: 401, 403, 404, 417 or 429."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class MobileUnavailable(Exception):
    """503 with ``Retry-After``: the identity source, the library or the queue is unavailable."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.retry_after_seconds = min(max(int(retry_after_seconds), 1), 60)


@runtime_checkable
class TokenIdentity(Protocol):
    def verify(self, token: str, *, client_ip: str) -> StudentPrincipal:
        """The student the bearer token belongs to; ``MobileRefusal(401/429)`` or ``MobileUnavailable``."""
        ...


@runtime_checkable
class EnrollmentReader(Protocol):
    def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
        """Live ``LMS Enrollment`` check; raises ``MobileUnavailable`` when it cannot answer."""
        ...


@runtime_checkable
class SelectionResolver(Protocol):
    async def resolve(
        self, *, owner_user_id: str, course: str, lesson: str | None, images: tuple[Any, ...] = (),
        lessons: tuple[str, ...] = (), files: tuple[UUID, ...] = (),
    ) -> Any | None:
        """The authorized ``NativeLibrarySelection`` (with the question's image references), or ``None``
        when the course has nothing to search.

        No ``lessons`` and no ``files``: the whole course.  Otherwise exactly
        those lessons and the student's own files, nothing else of the course.
        """
        ...


@runtime_checkable
class QuestionImageStager(Protocol):
    def stage(self, *, channel_id: str, message_id: str, content: bytes, index: int = 0) -> Any:
        """Store the ``index``-th question image; its ``NativeImageAttachmentReference``, or ``ValueError``."""
        ...

    def forget(self, *, channel_id: str, message_id: str) -> None:
        """Drop a stored question image (the question was not accepted)."""
        ...


@runtime_checkable
class JobAcceptor(Protocol):
    async def accept(self, source: Any, *, library_selection: Any) -> UUID:
        """Write the answer job of a verified source; its job id."""
        ...


@runtime_checkable
class SourceFactory(Protocol):
    def __call__(
        self, *, owner_user_id: str, channel_id: str, message_id: str, question: str, asked_at: datetime
    ) -> Any:
        """The verified source of a new question; ``MobileRefusal(417)`` when it cannot be one."""
        ...


@runtime_checkable
class TurnCitationReader(Protocol):
    def citations(self, job: TurnJob) -> list[TurnCitationRow]:
        """The displayed (cited, still published) sources of a delivered answer, in label order."""
        ...


@dataclass
class AssistantMobileService:
    settings: AssistantMobileSettings
    verifier: TokenIdentity
    enrollments: EnrollmentReader
    store: MobileTurnStore
    acceptor: JobAcceptor
    source_factory: SourceFactory
    citation_reader: TurnCitationReader
    #: The stored answer without its «📚 المصادر» block (the app shows ``citations[]``).
    answer_text: Callable[[str], str]
    #: The ``(number, "<book> — ص <page>")`` lines of that block (``cited_source_lines``).
    cited_lines: Callable[[str], tuple[tuple[int, str], ...]]
    #: One ``SelectionResolver`` per HTTP request (it reads the request's runtime).
    selection_factory: Callable[[Any], SelectionResolver]
    site: str
    #: The presentation edge's last text step on the answer and each citation
    #: title (plan P3: ``scr.shared.bidi``); the stored answer stays unmarked.
    present_text: Callable[[str], str] = lambda text: text
    #: Where a question's image waits for the dispatcher (``None``: images are refused with 503).
    image_stager: QuestionImageStager | None = None
    #: One ``CourseCatalog`` per HTTP request (``None``: the course menu answers 503).
    course_catalog_factory: Callable[[Any], CourseCatalog] | None = None
    #: Releases the conversation's material binding before a ``material: none``
    #: question (``owner_user_id``, ``site``, ``channel_id``); ``None`` keeps it.
    release_material: Callable[..., Any] | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    monotonic: Callable[[], float] = time.monotonic

    # -- identity ----------------------------------------------------------

    async def identify(self, token: str, *, client_ip: str) -> StudentPrincipal:
        return await anyio.to_thread.run_sync(lambda: self.verifier.verify(token, client_ip=client_ip))

    def selections(self, request: Any) -> SelectionResolver:
        """The selection resolver of one HTTP request."""

        return self.selection_factory(request)

    # -- POST /v1/assistant/ask ------------------------------------------

    async def ask(
        self, owner_user_id: str, body: bytes, *, selections: SelectionResolver, images: tuple[bytes, ...] = ()
    ) -> dict[str, Any]:
        request = self._parse(body)
        digest = _turn_digest(request)
        existing = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=request.request_id)
        if existing is not None:
            return await self._replay(existing, request, digest, selections=selections, image=images)
        since = self.clock() - timedelta(seconds=self.settings.rate_window_seconds)
        recent = await self._call(self.store.count_since, owner_user_id=owner_user_id, since=since)
        if recent >= self.settings.rate_limit_per_window:
            raise MobileRefusal(429, "Too many questions. Please wait and try again.")
        command = parse_assistant_command(request.question)
        if command is not None and not command.bare:
            # Raven's course commands (``/مواد`` ...) choose courses in a chat;
            # the app sends the course with every question instead.
            return self._envelope(TurnView("invalid_request", request.request_id, request.course, request.lesson, None, None))
        if not await self._call(self.enrollments.is_enrolled, owner_user_id=owner_user_id, course=request.course):
            raise MobileRefusal(403, "You are not enrolled in this course.")
        channel = mobile_channel_id(self.site, owner_user_id, request.course)
        message = mobile_message_id(request.request_id)
        if request.effective_material == "none" and images:
            raise MobileRefusal(417, "Images need course material; choose the course or a lesson.")
        staged = await self._stage_image(channel, message, images)
        selection = await self._selection(request, owner_user_id=owner_user_id, selections=selections, images=staged)
        if selection is None and request.effective_material != "none":
            # Enrolled, but the course has no indexed source yet: nothing to
            # search and no question worth a model call.  No turn is stored.
            await self._forget_image(channel, message, staged)
            return self._envelope(TurnView("no_sources", request.request_id, request.course, request.lesson, None, None))
        record = TurnRecord(
            job_id=deterministic_job_id(self.site, channel, message, 0), owner_user_id=owner_user_id,
            request_id=request.request_id, site=self.site, channel_id=channel, course=request.course,
            lesson=request.lesson, mode=request.mode, question_digest=digest, created_at=self.clock(),
        )
        try:
            await self._call(self.store.insert, record)
        except TurnExists:
            # A concurrent request with the same ``request_id`` won: replay it.
            winner = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=request.request_id)
            if winner is None:
                raise MobileUnavailable("turn unavailable") from None
            return await self._replay(winner, request, digest, selections=selections)
        await self._accept(record, request.question, selection, images=staged)
        return self._envelope(await self._wait(record))

    async def _replay(
        self, record: TurnRecord, request: AssistantAskRequest, digest: str, *, selections: SelectionResolver,
        image: tuple[bytes, ...] = (),
    ) -> dict[str, Any]:
        if (record.course, record.lesson, record.mode, record.question_digest) != (
            request.course, request.lesson, request.mode, digest
        ):
            raise MobileRefusal(417, "request_id was already used for another question.")
        if await self._call(self.store.job, record) is None:
            # Recorded, but the process stopped before the job was written.
            message = mobile_message_id(record.request_id)
            images = await self._stage_image(record.channel_id, message, image)
            # The digest binds the selection, so this request names the same one.
            selection = await self._selection(
                request, owner_user_id=record.owner_user_id, selections=selections, images=images
            )
            if selection is None and request.effective_material != "none":
                await self._forget_image(record.channel_id, message, images)
                await self._call(self.store.delete_unaccepted, record)
                return self._envelope(TurnView("no_sources", record.request_id, record.course, record.lesson, None, None))
            await self._accept(record, request.question, selection, images=images)
        return self._envelope(await self._wait(record))

    async def _selection(
        self, request: AssistantAskRequest, *, owner_user_id: str, selections: SelectionResolver,
        images: tuple[Any, ...],
    ) -> Any | None:
        """What the question searches; ``None`` for ``material: none`` (the model alone)."""

        if request.effective_material == "none":
            return None
        return await selections.resolve(
            owner_user_id=owner_user_id, course=request.course, lesson=request.lesson, images=images,
            lessons=request.selected_lessons if request.effective_material == "selection" else (),
            files=request.selected_files,
        )

    async def _stage_image(self, channel: str, message: str, images: tuple[bytes, ...]) -> tuple[Any, ...]:
        """The question's image references, one stored reference per image in send order."""

        if not images:
            return ()
        if len(images) > self.settings.max_images:
            raise MobileRefusal(417, f"Send at most {self.settings.max_images} images with one question.")
        if self.image_stager is None:
            raise MobileUnavailable("question images are not configured")
        stager = self.image_stager
        references = []
        for index, content in enumerate(images):
            try:
                references.append(await anyio.to_thread.run_sync(
                    lambda content=content, index=index: stager.stage(
                        channel_id=channel, message_id=message, content=content, index=index,
                    )
                ))
            except ValueError:
                await self._forget_image(channel, message, (True,))
                raise MobileRefusal(
                    417, "Each image must be a PNG, JPEG, WebP, BMP, TIFF, GIF or DICOM file of at most 25 MB."
                ) from None
            except Exception:  # noqa: BLE001 - the image store is down: retry later
                raise MobileUnavailable("question image store unavailable") from None
        return tuple(references)

    async def _forget_image(self, channel: str, message: str, images: tuple[Any, ...]) -> None:
        if not images or self.image_stager is None:
            return
        stager = self.image_stager
        try:
            await anyio.to_thread.run_sync(lambda: stager.forget(channel_id=channel, message_id=message))
        except Exception:  # noqa: BLE001 - the TTL removes it anyway
            pass

    async def _accept(self, record: TurnRecord, question: str, selection: Any, *, images: tuple[Any, ...] = ()) -> None:
        message = mobile_message_id(record.request_id)
        try:
            source = self.source_factory(
                owner_user_id=record.owner_user_id, channel_id=record.channel_id,
                message_id=mobile_message_id(record.request_id), question=question, asked_at=record.created_at,
            )
        except MobileRefusal:
            await self._forget_image(record.channel_id, message, images)
            await self._call(self.store.delete_unaccepted, record)
            raise MobileRefusal(417, "The question could not be accepted.") from None
        try:
            if selection is None and self.release_material is not None:
                # The model alone: a conversation bound to course material
                # refuses a selection-less question until it is released.
                await self._call(self.release_material, owner_user_id=record.owner_user_id, site=record.site,
                                 channel_id=record.channel_id)
            job_id = await self.acceptor.accept(source, library_selection=selection)
        except (MobileUnavailable, MobileRefusal):
            await self._forget_image(record.channel_id, message, images)
            await self._call(self.store.delete_unaccepted, record)
            raise
        if job_id != record.job_id:
            raise MobileUnavailable("job identity mismatch")

    async def _wait(self, record: TurnRecord) -> TurnView:
        deadline = self.monotonic() + self.settings.sync_wait_seconds
        while True:
            view = await self.view(record)
            remaining = deadline - self.monotonic()
            if view.status != "request_in_progress" or remaining <= 0:
                return view
            await anyio.sleep(min(self.settings.poll_interval_seconds, remaining))

    # -- GET /v1/assistant/turns/{request_id} ----------------------------

    async def turn(self, owner_user_id: str, request_id: str) -> dict[str, Any]:
        record = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=self._request_id(request_id, 404))
        if record is None:
            raise MobileRefusal(404, "Turn not found.")
        return self._envelope(await self.view(record))

    # -- GET /v1/assistant/status ----------------------------------------

    def status(self) -> dict[str, Any]:
        """Whether the app shows the grounded assistant screen (``ASSISTANT_MOBILE_GROUNDED_ENABLED``)."""

        return envelope(
            {"assistant_grounded": self.settings.grounded_enabled}, now=self.clock(), zone=self.settings.zone
        )

    # -- GET /v1/assistant/courses ---------------------------------------

    async def courses(self, owner_user_id: str, request: Any) -> dict[str, Any]:
        """The courses the student may pick, with the LMS name and the shown title (2026-11-04)."""

        if self.course_catalog_factory is None:
            raise MobileUnavailable("the course menu is not composed")
        offered = await self.course_catalog_factory(request).courses(owner_user_id=owner_user_id)
        return envelope(
            {"courses": [course.payload() for course in offered]}, now=self.clock(), zone=self.settings.zone
        )

    async def lessons(self, owner_user_id: str, course: str, request: Any) -> dict[str, Any]:
        """One selectable course's chapters and lessons, the names ``lessons`` in ``ask`` takes."""

        try:
            course = native_lms_name(course)
        except ValueError:
            raise MobileRefusal(417, "course is invalid.") from None
        if self.course_catalog_factory is None:
            raise MobileUnavailable("the course menu is not composed")
        chapters = await self.course_catalog_factory(request).lessons(owner_user_id=owner_user_id, course=course)
        return envelope(
            {"course": course, "chapters": [chapter.payload() for chapter in chapters]},
            now=self.clock(), zone=self.settings.zone,
        )

    # -- GET /v1/assistant/turns -----------------------------------------

    async def turns(
        self, owner_user_id: str, *, limit: str | None, before: str | None, course: str | None = None
    ) -> dict[str, Any]:
        if course is not None:
            try:
                course = native_lms_name(course)
            except ValueError:
                raise MobileRefusal(417, "course is invalid.") from None
        size = DEFAULT_LIST_LIMIT
        if limit is not None:
            if not limit.isdigit() or not 1 <= int(limit) <= MAX_LIST_LIMIT:
                raise MobileRefusal(417, f"limit must be between 1 and {MAX_LIST_LIMIT}.")
            size = int(limit)
        cursor = None
        if before is not None:
            cursor = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=self._request_id(before, 417))
            if cursor is None or (course is not None and cursor.course != course):
                raise MobileRefusal(417, "before is not one of your turns.")
        records = await self._call(
            self.store.page, owner_user_id=owner_user_id, limit=size + 1, before=cursor, course=course
        )
        page = records[:size]
        views = [turn_payload(await self.view(record), self.settings.zone) for record in page]
        data = {
            "turns": views,
            "course": course,
            "limit": size,
            "before": str(cursor.request_id) if cursor is not None else None,
            "next_before": str(page[-1].request_id) if len(records) > size else None,
        }
        return envelope(data, now=self.clock(), zone=self.settings.zone)

    # -- shared ------------------------------------------------------------

    async def view(self, record: TurnRecord) -> TurnView:
        job: TurnJob | None = await self._call(self.store.job, record)
        status = status_for_job(
            job.state if job is not None else None,
            outcome=job.outcome if job is not None else None,
            failure_kind=job.failure_kind if job is not None else None,
        )
        answer = None
        citations: tuple[MobileCitation, ...] = ()
        if job is not None and job.state == "delivered":
            rows = await self._call(self.citation_reader.citations, job)
            citations = self._citations(job.answer_content, rows, course=record.course)
            if status in _ANSWER_STATUSES and record.mode == "answer" and job.answer_content:
                answer = self.present_text(self.answer_text(job.answer_content))
        return TurnView(
            status=status, request_id=record.request_id, course=record.course, lesson=record.lesson,
            turn_id=str(record.job_id), created_at=record.created_at, answer=answer, citations=citations,
        )

    def _citations(self, answer: str | None, rows: Any, *, course: str) -> tuple[MobileCitation, ...]:
        """One citation per ``{{n}}`` of the delivered text, in number order (2026-11-03).

        The numbers, books and pages are read back from the answer's own
        «المصادر» block, so ``citations[n - 1]`` is always ``{{n}}``; the LMS
        course and lesson come from the cited source with that book title.
        An answer with no numbered block (an older one) keeps one row per
        cited source, unnumbered.
        """

        lines = self.cited_lines(answer) if isinstance(answer, str) else ()
        if not lines:
            return tuple(
                MobileCitation(
                    course=row.course or course, lesson=row.lesson,
                    title=self.present_text(row.title) if isinstance(row.title, str) else row.title,
                    **_source_fields(row),
                )
                for row in rows
            )
        citations = []
        for number, line in sorted(lines):
            title, _dash, page = line.partition(_SOURCE_LINE_DASH)
            row = next((item for item in rows if _same_title(item.title, title)
                        or _same_title(getattr(item, "source_name", None), title)), None)
            citations.append(MobileCitation(
                course=(row.course if row is not None else None) or course,
                lesson=row.lesson if row is not None else None,
                title=self.present_text(title), number=number, page=page.strip() or None,
                **(_source_fields(row) if row is not None else {}),
            ))
        return tuple(citations)

    def _envelope(self, turn: TurnView) -> dict[str, Any]:
        return envelope(turn_payload(turn, self.settings.zone), now=self.clock(), zone=self.settings.zone)

    @staticmethod
    def _parse(body: bytes) -> AssistantAskRequest:
        try:
            return AssistantAskRequest.model_validate_json(body)
        except ValidationError:
            raise MobileRefusal(417, "Invalid request.") from None

    @staticmethod
    def _request_id(value: str, status_code: int) -> UUID:
        try:
            parsed = UUID(value)
        except (ValueError, TypeError, AttributeError):
            raise MobileRefusal(status_code, "Turn not found." if status_code == 404 else "Invalid request_id.") from None
        if parsed.version != 4:
            raise MobileRefusal(status_code, "Turn not found." if status_code == 404 else "Invalid request_id.")
        return parsed

    @staticmethod
    async def _call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(lambda: function(*args, **kwargs))


#: How a block line separates the book from its page (``numbered_source_line``).
_SOURCE_LINE_DASH = " — "


def _source_fields(row: Any) -> dict[str, Any]:
    """What opens a cited source: a student file's id, or an LMS lesson's positions."""

    return {
        "file_id": getattr(row, "file_id", None),
        "chapter_number": getattr(row, "chapter_number", None),
        "lesson_number": getattr(row, "lesson_number", None),
    }


def _same_title(resource_title: Any, line_title: str) -> bool:
    """Whether a cited resource is the book a block line names (the line may shorten it with ``…``)."""

    if not isinstance(resource_title, str):
        return False
    whole = " ".join(resource_title.split())
    shown = " ".join(line_title.split())
    return whole == shown or (shown.endswith("…") and whole.startswith(shown[:-1].rstrip()))


def _turn_digest(request: AssistantAskRequest) -> str:
    """What a replayed ``request_id`` must repeat: the question, and since 2026-11-04 its selection.

    A request without the new fields keeps the question's own digest, so a
    turn stored before them still replays.
    """

    if not request.extends_the_first_contract:
        return canonical_question_digest(request.question)
    bound = json.dumps(
        [request.question, request.effective_material, list(request.selected_lessons),
         [str(item) for item in request.selected_files]],
        ensure_ascii=False, separators=(",", ":"),
    )
    return canonical_question_digest(bound)

