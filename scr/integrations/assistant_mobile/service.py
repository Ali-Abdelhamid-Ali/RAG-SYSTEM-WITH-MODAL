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
* **General conversation** (2026-11-10, plan wave 3): a question with
  ``material: none`` (the default) or with images may omit ``course``; it
  goes to the student's general conversation (``mobile_general_channel_id``,
  its own history), and no enrolment is read.  Any other course-less
  question is 417.  ``GET turns?general=true`` / ``turns?conversation_id=``
  without a course and ``GET conversations`` without a course list them.
* **Idempotency**: one turn per ``(student, request_id)``
  (``rag_mobile_assistant_turns``); the job id is deterministic in the
  student, the course and the ``request_id``, so a replay finds the same
  turn and never sends a second question to the model.  A replay that
  changes the course, lesson, mode, question or ordered image bytes is refused
  (417). New requests bind image bytes, including the empty image list. A
  matching new turn without a job can resume; legacy turns without a job
  remain in progress because their original image bytes are unknown.
* **Rate limit** (R5, 2026-11-05): at most ``rate_limit_per_window`` new
  questions per student per ``rate_window_seconds`` on Raven and mobile
  together (the student's answer jobs in ``rag_chat_jobs``, so every replica
  and both channels agree), else 429.  A replay is not a new question.
* **Waking model** (B3): while the answer waits for a cold GPU
  (``failure_kind=model_cold_start``), ``request_in_progress`` says so in
  ``message`` (``MODEL_WAKING_MESSAGE``).
* **The wait**: ``ask`` re-reads the job every ``poll_interval_seconds`` with
  ``anyio.sleep`` -- no worker thread is held between reads -- for at most
  ``sync_wait_seconds``; then it answers ``request_in_progress`` with the
  same ``request_id`` and the app polls ``GET /v1/assistant/turns/{id}``
  (or long-polls it with ``?wait=<seconds>``, at most
  ``turn_wait_max_seconds``).  With a ``JobDoneWaiter`` (capacity review
  B2/B10, 2026-11-10) each pause between reads ends early when the
  dispatcher announces the job's end; the row read stays the authority, so
  a lost message or Redis down only leaves the polling.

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
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, AsyncContextManager, Protocol, runtime_checkable
from uuid import UUID

import anyio
from pydantic import ValidationError

from scr.integrations.assistant_commands import parse_assistant_command
from scr.integrations.assistant_mobile.courses import CourseCatalog
from scr.DB.crud.jobs import MODEL_COLD_START_FAILURE_KIND
from scr.integrations.assistant_mobile.contract import (
    MODEL_WAKING_MESSAGE,
    AssistantAskRequest,
    MobileCitation,
    TurnView,
    envelope,
    iso_with_offset,
    status_for_job,
    turn_payload,
)
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.job_done_notify import JobDoneWaiter
from scr.integrations.assistant_mobile.store import (
    ConversationRow,
    MobileTurnStore,
    TurnCitationRow,
    TurnExists,
    TurnJob,
    TurnRecord,
)
from scr.integrations.raven_job_contract import canonical_question_digest, deterministic_job_id
from scr.shared.owned_async_task import run_owned
from scr.observability import correlation_context
from scr.shared.lms_access import native_lms_name
from scr.shared.mobile_channel import mobile_channel_id, mobile_general_channel_id, mobile_message_id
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
    "client_request_fields",
    "refusal_reason",
]

LOGGER = logging.getLogger(__name__)
MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
_ANSWER_STATUSES = frozenset({"answered", "no_sources"})


#: A refusal's ``reason``: a fixed code label (the ``mobile_refusal`` log line's
#: ``refusal_reason``), never text the student or Frappe wrote.
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def refusal_reason(reason: str, default: str) -> str:
    """``reason`` when it is a code label, else ``default`` (a log line never carries free text)."""

    return reason if isinstance(reason, str) and _REASON.fullmatch(reason) else default


_CLIENT_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def client_request_fields(request_id: Any) -> dict[str, str]:
    """``{"client_request_id": ...}`` for a valid opaque id (the app's UUID), else nothing."""

    value = str(request_id) if isinstance(request_id, (str, UUID)) else None
    return {"client_request_id": value} if value is not None and _CLIENT_REQUEST_ID.fullmatch(value) else {}


class MobileRefusal(Exception):
    """A Frappe-shaped HTTP error: 401, 403, 404, 417 or 429.

    ``reason`` (plan 2026-11-10, phase 1) is the fixed code label the route
    logs with the refusal; the ``message`` is the student's and is never logged.
    """

    def __init__(self, status_code: int, message: str, *, reason: str = "refused") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.reason = refusal_reason(reason, "refused")


class MobileUnavailable(Exception):
    """503 with ``Retry-After``: the identity source, the library or the queue is unavailable."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1, reason: str = "unavailable") -> None:
        super().__init__(message)
        self.retry_after_seconds = min(max(int(retry_after_seconds), 1), 60)
        self.reason = refusal_reason(reason, "unavailable")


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

    def for_images(self, *, images: tuple[Any, ...]) -> Any:
        """The selection of a question with images: those images and no material
        (student-modes plan 2026-11-09) -- nothing is searched."""
        ...


class QuestionRequestScope(Protocol):
    def __call__(self, *, site: str, owner: str, request_id: UUID) -> AsyncContextManager[None]: ...


@runtime_checkable
class QuestionImageStager(Protocol):
    def stage(self, *, owner_user_id: str, identity_epoch: str | None, channel_id: str, message_id: str, content: bytes, index: int = 0) -> Any:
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
    #: "Job ended" hints (``job_done_notify``); ``None``: the wait polls only.
    job_done: JobDoneWaiter | None = None
    request_scope_factory: QuestionRequestScope | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    monotonic: Callable[[], float] = time.monotonic

    # -- identity ----------------------------------------------------------

    async def identify(self, token: str, *, client_ip: str, require_epoch: bool = False) -> StudentPrincipal:
        if require_epoch:
            return await anyio.to_thread.run_sync(lambda: self.verifier.verify(token, client_ip=client_ip, require_epoch=True))
        return await anyio.to_thread.run_sync(lambda: self.verifier.verify(token, client_ip=client_ip))

    def selections(self, request: Any) -> SelectionResolver:
        """The selection resolver of one HTTP request."""

        return self.selection_factory(request)

    # -- POST /v1/assistant/ask ------------------------------------------

    async def ask(
        self, owner_user_id: str, body: bytes, *, selections: SelectionResolver, images: tuple[bytes, ...] = (),
        identity_epoch: str | None = None
    ) -> dict[str, Any]:
        request = self._parse(body)
        if request.image_only and not images:
            # Parity with Raven B1 (2026-11-10): no text is a question only as images.
            raise MobileRefusal(417, "Invalid request.", reason="image_only_without_images")
        if request.general and request.effective_material != "none" and not images:
            raise MobileRefusal(
                417, "course is required unless material is none or the question carries images.", reason="course_required",
            )
        async def accept_in_scope():
            scope = (self.request_scope_factory(site=self.site, owner=owner_user_id, request_id=request.request_id)
                     if self.request_scope_factory else nullcontext())
            async with scope:
                return await self._ask_locked(owner_user_id, request, selections=selections,
                                              images=images, identity_epoch=identity_epoch)

        result = await run_owned(accept_in_scope(), cancellation_wins=True)
        if isinstance(result, TurnRecord):
            return self._envelope(await self._wait(result))
        return result

    async def _ask_locked(self, owner_user_id, request, *, selections, images, identity_epoch) -> TurnRecord | dict[str, Any]:
        digest = await self._call(_request_digest, request, images)
        existing = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=request.request_id)
        if existing is not None:
            return await self._replay(existing, request, digest, selections=selections, image=images, identity_epoch=identity_epoch)
        since = self.clock() - timedelta(seconds=self.settings.rate_window_seconds)
        recent = await self._call(self.store.count_since, owner_user_id=owner_user_id, since=since)
        if recent >= self.settings.rate_limit_per_window:
            raise MobileRefusal(429, "Too many questions. Please wait and try again.", reason="rate_limited")
        command = parse_assistant_command(request.question)
        if command is not None and not command.bare:
            # Raven's course commands (``/مواد`` ...) choose courses in a chat;
            # the app sends the course with every question instead.
            return self._envelope(TurnView("invalid_request", request.request_id, request.course, request.lesson, None, None,
                                           question=request.question))
        if not request.general and not await self._call(
            self.enrollments.is_enrolled, owner_user_id=owner_user_id, course=request.course,
        ):
            raise MobileRefusal(403, "You are not enrolled in this course.", reason="not_enrolled")
        channel = self._channel(owner_user_id, request.course, request.conversation)
        message = mobile_message_id(request.request_id)
        staged = await self._stage_image(owner_user_id, channel, message, images, identity_epoch)
        selection = await self._selection(request, owner_user_id=owner_user_id, selections=selections, images=staged)
        if selection is None and request.effective_material != "none":
            # Enrolled, but the course has no indexed source yet: nothing to
            # search and no question worth a model call.  No turn is stored.
            await self._forget_image(channel, message, staged)
            return self._envelope(TurnView("no_sources", request.request_id, request.course, request.lesson, None, None,
                                           question=request.question))
        record = TurnRecord(
            job_id=deterministic_job_id(self.site, channel, message, 0), owner_user_id=owner_user_id,
            request_id=request.request_id, site=self.site, channel_id=channel, course=request.course,
            lesson=request.lesson, mode=request.mode, question_digest=digest, created_at=self.clock(),
            conversation_id=request.conversation,
        )
        try:
            await self._call(self.store.insert, record)
        except TurnExists:
            # A concurrent request with the same ``request_id`` won: replay it.
            winner = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=request.request_id)
            if winner is None:
                raise MobileUnavailable("turn unavailable", reason="turn_race_lost") from None
            return await self._replay(winner, request, digest, selections=selections, image=images, identity_epoch=identity_epoch)
        await self._accept(record, request.question, selection, images=staged, identity_epoch=identity_epoch)
        return record

    async def _replay(
        self, record: TurnRecord, request: AssistantAskRequest, digest: str, *, selections: SelectionResolver,
        image: tuple[bytes, ...] = (), identity_epoch: str | None = None,
    ) -> TurnRecord | dict[str, Any]:
        legacy = record.question_digest == _turn_digest(request)
        if (record.course, record.lesson, record.mode, record.channel_id) != (
            request.course, request.lesson, request.mode,
            self._channel(record.owner_user_id, request.course, request.conversation),
        ) or (record.question_digest != digest and not legacy):
            raise MobileRefusal(417, "request_id was already used for another question.", reason="request_id_reused")
        if await self._call(self.store.job, record) is None:
            if legacy:
                # Historical image bytes were not bound; leave the turn for reconciliation.
                return record
            # Recorded, but the process stopped before the job was written.
            message = mobile_message_id(record.request_id)
            images = await self._stage_image(record.owner_user_id, record.channel_id, message, image, identity_epoch)
            # The digest binds the selection, so this request names the same one.
            selection = await self._selection(
                request, owner_user_id=record.owner_user_id, selections=selections, images=images
            )
            if selection is None and request.effective_material != "none":
                if await self._call(self.store.delete_unaccepted, record):
                    await self._forget_image(record.channel_id, message, images)
                return self._envelope(TurnView("no_sources", record.request_id, record.course, record.lesson, None, None,
                                               question=request.question))
            await self._accept(record, request.question, selection, images=images, identity_epoch=identity_epoch)
        return record

    async def _selection(
        self, request: AssistantAskRequest, *, owner_user_id: str, selections: SelectionResolver,
        images: tuple[Any, ...],
    ) -> Any | None:
        """What the question searches; ``None`` for ``material: none`` (the model alone).

        Student-modes plan 2026-11-09 (owner): a question with images is the
        images and its text only, whatever material was chosen -- no search.
        """

        if images:
            return selections.for_images(images=images)
        if request.effective_material == "none":
            return None
        return await selections.resolve(
            owner_user_id=owner_user_id, course=request.course, lesson=request.lesson, images=images,
            lessons=request.selected_lessons if request.effective_material == "selection" else (),
            files=request.selected_files,
        )

    async def _stage_image(self, owner_user_id: str, channel: str, message: str, images: tuple[bytes, ...], identity_epoch: str | None) -> tuple[Any, ...]:
        """The question's image references, one stored reference per image in send order."""

        if not images:
            return ()
        if len(images) > self.settings.max_images:
            raise MobileRefusal(
                417, f"Send at most {self.settings.max_images} images with one question.", reason="too_many_images",
            )
        if self.image_stager is None:
            raise MobileUnavailable("question images are not configured", reason="images_not_configured")
        stager = self.image_stager
        references = []
        for index, content in enumerate(images):
            try:
                references.append(await anyio.to_thread.run_sync(
                    lambda content=content, index=index: stager.stage(
                        owner_user_id=owner_user_id, identity_epoch=identity_epoch, channel_id=channel, message_id=message, content=content, index=index,
                    )
                ))
            except ValueError:
                await self._forget_image(channel, message, (True,))
                raise MobileRefusal(
                    417, "Each image must be a PNG, JPEG, WebP, BMP, TIFF, GIF or DICOM file of at most 25 MB.",
                    reason="unsupported_image",
                ) from None
            except Exception:  # noqa: BLE001 - the image store is down: retry later
                raise MobileUnavailable("question image store unavailable", reason="image_store_unavailable") from None
        return tuple(references)

    async def _forget_image(self, channel: str, message: str, images: tuple[Any, ...]) -> None:
        if not images or self.image_stager is None:
            return
        stager = self.image_stager
        try:
            await anyio.to_thread.run_sync(lambda: stager.forget(channel_id=channel, message_id=message))
        except Exception:  # noqa: BLE001 - the TTL removes it anyway
            pass

    async def _accept(self, record: TurnRecord, question: str, selection: Any, *, images: tuple[Any, ...] = (), identity_epoch: str | None = None) -> None:
        message = mobile_message_id(record.request_id)
        try:
            source = self.source_factory(
                owner_user_id=record.owner_user_id, channel_id=record.channel_id,
                message_id=mobile_message_id(record.request_id), question=question, asked_at=record.created_at,
            )
        except MobileRefusal:
            if await self._call(self.store.delete_unaccepted, record):
                await self._forget_image(record.channel_id, message, images)
            raise MobileRefusal(417, "The question could not be accepted.", reason="source_refused") from None
        try:
            if selection is None and self.release_material is not None:
                # The model alone: a conversation bound to course material
                # refuses a selection-less question until it is released.
                epoch_args = {"identity_epoch": identity_epoch} if identity_epoch is not None else {}
                await self._call(self.release_material, owner_user_id=record.owner_user_id, site=record.site,
                                 channel_id=record.channel_id, **epoch_args)
            # Plan 2026-11-10 (phase 1): the app's own ``request_id`` rides on
            # the acceptance's ``job_transition`` line, so the app's request
            # and the job are joined in the log.  Only a validated opaque id.
            with correlation_context(**client_request_fields(record.request_id)):
                job_id = await self.acceptor.accept(source, library_selection=selection)
        except (MobileUnavailable, MobileRefusal):
            if await self._call(self.store.delete_unaccepted, record):
                await self._forget_image(record.channel_id, message, images)
            raise
        if job_id != record.job_id:
            raise MobileUnavailable("job identity mismatch", reason="job_identity_mismatch")

    async def _wait(self, record: TurnRecord, seconds: float | None = None) -> TurnView:
        """Re-read the job until it ends or ``seconds`` (default ``sync_wait_seconds``) pass.

        Capacity review 2026-11-09 (B10): the gap between re-reads grows
        (``poll_backoff``, capped at ``poll_max_seconds``), so a held ask reads
        the job about 11 times in 20 s instead of 40; 3500 held asks were
        7000 reads a second at a fixed half second.

        2026-11-10 (B2/B10): the job-done subscription is opened before the
        first read, so a job that ends in between still wakes the next
        pause; any error of the hint path is the plain sleep.
        """

        budget = self.settings.sync_wait_seconds if seconds is None else seconds
        if budget <= 0:
            return await self.view(record)  # nothing to wait for: no subscription either
        async with self._job_done_signal(record.job_id) as pause:
            deadline = self.monotonic() + budget
            interval = self.settings.poll_interval_seconds
            while True:
                view = await self.view(record)
                remaining = deadline - self.monotonic()
                if view.status != "request_in_progress" or remaining <= 0:
                    return view
                await pause(min(interval, remaining))
                interval = min(interval * self.settings.poll_backoff, self.settings.poll_max_seconds)

    @asynccontextmanager
    async def _job_done_signal(self, job_id: UUID) -> AsyncIterator[Callable[[float], Awaitable[Any]]]:
        """The pause between two reads: the job-done signal's wait, else ``anyio.sleep``."""

        subscription: Any = None
        signal: Any = None
        if self.job_done is not None:
            try:
                subscription = self.job_done.subscribe(job_id)
                signal = await subscription.__aenter__()
            except Exception:  # noqa: BLE001 - no hint: the wait polls as before
                LOGGER.warning("assistant_mobile_job_done_unavailable stage=subscribe")
                signal = None
        if signal is None:
            yield anyio.sleep
            return

        async def pause(seconds: float) -> None:
            started = self.monotonic()
            try:
                await signal.wait(seconds)
            except Exception:  # noqa: BLE001 - the hint failed: sleep what is left of the pause
                LOGGER.warning("assistant_mobile_job_done_unavailable stage=wait")
                await anyio.sleep(max(0.0, seconds - (self.monotonic() - started)))

        try:
            yield pause
        finally:
            with suppress(Exception):
                await subscription.__aexit__(None, None, None)

    # -- GET /v1/assistant/turns/{request_id} ----------------------------

    async def turn(
        self, owner_user_id: str, request_id: str, *, conversation_id: str | None = None, wait: str | None = None,
    ) -> dict[str, Any]:
        """One turn; with ``wait`` (seconds) held until it ends, at most ``turn_wait_max_seconds``."""

        seconds = self._wait_seconds(wait)
        record = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=self._request_id(request_id, 404))
        if record is None:
            raise MobileRefusal(404, "Turn not found.", reason="turn_not_found")
        if conversation_id is not None:
            # W6: a turn read as part of one conversation must belong to it.
            conversation = self._conversation(conversation_id, 404)
            if record.channel_id != self._channel(owner_user_id, record.course, conversation):
                raise MobileRefusal(404, "Turn not found.", reason="turn_not_in_conversation")
        if seconds > 0:
            return self._envelope(await self._wait(record, seconds))
        return self._envelope(await self.view(record))

    def _wait_seconds(self, wait: str | None) -> float:
        """``?wait=``: a number of seconds >= 0, capped at ``turn_wait_max_seconds``; else 417."""

        if wait is None:
            return 0.0
        try:
            seconds = float(wait)
        except ValueError:
            raise MobileRefusal(417, "wait must be a number of seconds.", reason="invalid_wait") from None
        if not math.isfinite(seconds) or seconds < 0:
            raise MobileRefusal(417, "wait must be a number of seconds.", reason="invalid_wait")
        return min(seconds, self.settings.turn_wait_max_seconds)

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
            raise MobileUnavailable("the course menu is not composed", reason="course_menu_not_composed")
        offered = await self.course_catalog_factory(request).courses(owner_user_id=owner_user_id)
        return envelope(
            {"courses": [course.payload() for course in offered]}, now=self.clock(), zone=self.settings.zone
        )

    async def lessons(self, owner_user_id: str, course: str, request: Any) -> dict[str, Any]:
        """One selectable course's chapters and lessons, the names ``lessons`` in ``ask`` takes."""

        try:
            course = native_lms_name(course)
        except ValueError:
            raise MobileRefusal(417, "course is invalid.", reason="invalid_course") from None
        if self.course_catalog_factory is None:
            raise MobileUnavailable("the course menu is not composed", reason="course_menu_not_composed")
        chapters = await self.course_catalog_factory(request).lessons(owner_user_id=owner_user_id, course=course)
        return envelope(
            {"course": course, "chapters": [chapter.payload() for chapter in chapters]},
            now=self.clock(), zone=self.settings.zone,
        )

    # -- GET /v1/assistant/turns -----------------------------------------

    async def turns(
        self, owner_user_id: str, *, limit: str | None, before: str | None, course: str | None = None,
        conversation_id: str | None = None, general: str | None = None,
    ) -> dict[str, Any]:
        """The student's turns, newest first.

        No filter: every turn.  ``course``: that course's turns (and with
        ``conversation_id`` one conversation of it).  ``general=true``
        (2026-11-10): only the general (course-less) turns; a
        ``conversation_id`` without a course is one general conversation.
        """

        if course is not None:
            try:
                course = native_lms_name(course)
            except ValueError:
                raise MobileRefusal(417, "course is invalid.", reason="invalid_course") from None
        only_general = self._flag(general, "general")
        if only_general and course is not None:
            raise MobileRefusal(417, "general and course cannot be combined.", reason="general_with_course")
        conversation = None if conversation_id is None else self._conversation(conversation_id, 417)
        only_general = only_general or (conversation is not None and course is None)
        channel = None if conversation is None else self._channel(owner_user_id, course, conversation)
        size = self._limit(limit)
        cursor = None
        if before is not None:
            cursor = await self._call(self.store.find, owner_user_id=owner_user_id, request_id=self._request_id(before, 417))
            if cursor is None or (course is not None and cursor.course != course) or (
                only_general and cursor.course is not None
            ) or (channel is not None and cursor.channel_id != channel):
                raise MobileRefusal(417, "before is not one of your turns.", reason="invalid_cursor")
        records = await self._call(
            self.store.page, owner_user_id=owner_user_id, limit=size + 1, before=cursor, course=course,
            **({"channel_id": channel} if channel is not None else {}),
            **({"general": True} if only_general else {}),
        )
        page = records[:size]
        views = [turn_payload(await self.view(record), self.settings.zone) for record in page]
        data = {
            "turns": views,
            "course": course,
            "conversation_id": conversation,
            "limit": size,
            "before": str(cursor.request_id) if cursor is not None else None,
            "next_before": str(page[-1].request_id) if len(records) > size else None,
        }
        return envelope(data, now=self.clock(), zone=self.settings.zone)

    # -- GET /v1/assistant/conversations (M1, 2026-11-05) -----------------

    async def conversations(
        self, owner_user_id: str, *, course: str | None, limit: str | None, before: str | None,
    ) -> dict[str, Any]:
        """The student's conversations in one course, newest activity first.

        The default conversation (no ``conversation_id``) is listed with
        ``conversation_id: null``.  ``before`` is a previous page's
        ``next_before``: a conversation's id, or ``default`` for the default one.
        Without ``course`` (2026-11-10): the student's general conversations,
        listed the same way.
        """

        if course is not None:
            try:
                course = native_lms_name(course)
            except ValueError:
                raise MobileRefusal(417, "course is invalid.", reason="invalid_course") from None
        size = self._limit(limit)
        default_channel = self._channel(owner_user_id, course)
        rows = await self._call(self.store.conversations, owner_user_id=owner_user_id, course=course)
        listed = [
            row for row in rows
            if row.channel_id == default_channel or (
                row.conversation_id is not None
                and row.channel_id == self._channel(owner_user_id, course, row.conversation_id)
            )
        ]
        start = 0
        if before is not None:
            cursor = before if before == DEFAULT_CONVERSATION_CURSOR else self._conversation(before, 417)
            keys = [_conversation_cursor(row, default_channel) for row in listed]
            if cursor not in keys:
                raise MobileRefusal(417, "before is not one of your conversations.", reason="invalid_cursor")
            start = keys.index(cursor) + 1
        page = listed[start:start + size]
        more = len(listed) > start + size
        data = {
            "conversations": [
                {
                    "conversation_id": None if row.channel_id == default_channel else row.conversation_id,
                    "first_question": row.first_question,
                    "last_activity_at": iso_with_offset(row.last_activity_at, self.settings.zone),
                    "turn_count": row.turn_count,
                }
                for row in page
            ],
            "course": course,
            "limit": size,
            "before": before,
            "next_before": _conversation_cursor(page[-1], default_channel) if more else None,
        }
        return envelope(data, now=self.clock(), zone=self.settings.zone)

    # -- shared ------------------------------------------------------------

    def _channel(self, owner_user_id: str, course: str | None, conversation: str | None = None) -> str:
        """The conversation's channel: the course's, or the general one when there is no course."""

        if course is None:
            return mobile_general_channel_id(self.site, owner_user_id, conversation)
        return mobile_channel_id(self.site, owner_user_id, course, conversation)

    @staticmethod
    def _flag(value: str | None, name: str) -> bool:
        """A ``true``/``false`` query flag (absent is false); anything else is 417."""

        if value is None or value == "false":
            return False
        if value == "true":
            return True
        raise MobileRefusal(417, f"{name} must be true or false.", reason="invalid_flag")

    @staticmethod
    def _limit(limit: str | None) -> int:
        if limit is None:
            return DEFAULT_LIST_LIMIT
        if not limit.isdigit() or not 1 <= int(limit) <= MAX_LIST_LIMIT:
            raise MobileRefusal(417, f"limit must be between 1 and {MAX_LIST_LIMIT}.", reason="invalid_limit")
        return int(limit)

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
        waking = status == "request_in_progress" and job is not None and job.failure_kind == MODEL_COLD_START_FAILURE_KIND
        return TurnView(
            status=status, request_id=record.request_id, course=record.course, lesson=record.lesson,
            turn_id=str(record.job_id), created_at=record.created_at, answer=answer, citations=citations,
            question=job.question if job is not None else None,
            message=MODEL_WAKING_MESSAGE if waking else None,
        )

    def _citations(self, answer: str | None, rows: Any, *, course: str | None) -> tuple[MobileCitation, ...]:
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
            raise MobileRefusal(417, "Invalid request.", reason="invalid_body") from None

    @staticmethod
    def _conversation(value: str, status_code: int) -> str:
        """A ``conversation_id`` query value: a UUIDv4, as the channel id binds it."""

        try:
            parsed = UUID(value)
        except (ValueError, TypeError, AttributeError):
            raise MobileRefusal(
                status_code, "Turn not found." if status_code == 404 else "Invalid conversation_id.",
                reason="invalid_conversation_id",
            ) from None
        if parsed.version != 4:
            raise MobileRefusal(
                status_code, "Turn not found." if status_code == 404 else "Invalid conversation_id.",
                reason="invalid_conversation_id",
            )
        return str(parsed)

    @staticmethod
    def _request_id(value: str, status_code: int) -> UUID:
        try:
            parsed = UUID(value)
        except (ValueError, TypeError, AttributeError):
            raise MobileRefusal(
                status_code, "Turn not found." if status_code == 404 else "Invalid request_id.",
                reason="invalid_request_id",
            ) from None
        if parsed.version != 4:
            raise MobileRefusal(
                status_code, "Turn not found." if status_code == 404 else "Invalid request_id.",
                reason="invalid_request_id",
            )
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


#: The ``before`` / ``next_before`` value of the default conversation (it has no id).
DEFAULT_CONVERSATION_CURSOR = "default"


def _conversation_cursor(row: ConversationRow, default_channel: str) -> str:
    return DEFAULT_CONVERSATION_CURSOR if row.channel_id == default_channel else str(row.conversation_id)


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



def _request_digest(request: AssistantAskRequest, images: tuple[bytes, ...]) -> str:
    """Bind the exact ordered input bytes, including a proven empty image list."""
    from hashlib import sha256
    value = ["mobile-assistant-request-v2", _turn_digest(request),
             [sha256(image).hexdigest() for image in images]]
    return sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
