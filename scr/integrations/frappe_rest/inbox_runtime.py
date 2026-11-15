"""Composition root of the Raven inbox (WS2): poller + reconciler wiring.

It joins the ``raven`` inbox (``inbox.py``) to the two things it must not
import itself:

* **Acceptance.**  ``NativeJobInboxAcceptor`` hands each question to the
  existing use case ``raven_chat_service.accept_native_job`` -- the very
  function behind ``POST /v1/raven/jobs`` -- with a ``RavenJobRequest`` built
  from the Raven message and a request object that carries only the
  application (``request.app.state``).  No HTTP call, no copy of the
  acceptance logic: source revalidation, course commands, saved course and
  book selections, images and the durable job all run exactly as for the
  bridge.  Its HTTP-shaped refusals are mapped back: 503 is "retry later"
  (the cursor stays), 404/409/422 are "skip this revision".
* **Answer jobs.**  ``NativeAnswerJobsAdapter`` reads open answer jobs and
  cancels the one of a deleted question through ``RagChatJobRepository``.
* **Threads (W6, 2026-11-05).**  A question asked in a thread of the DM is
  accepted like any other; before that the acceptor seeds the thread with the
  DM's chosen courses through the existing M13 T16
  ``inherit_native_course_selection`` (copied only while the thread holds no
  job and no choice of its own).
* **A thread per question (2026-11-09).**  With
  ``RAVEN_INBOX_REPLY_IN_NEW_THREAD`` on, the poller's ``ReplyThreads`` opens
  a thread on each new DM question; ``NativeAnsweredQuestions`` tells it a
  question already answered in the DM, and ``parse_assistant_command`` keeps
  commands in the DM.
* **Student files (W6).**  ``LibraryInboxFileIntake`` is the inbox's
  ``InboxFileIntake`` over ``library_api.StudentFiles`` -- the private-file
  path the mobile upload uses -- with the student's actor from
  ``resolve_library_actor_for_owner`` and the conversation's chosen course.

``build_raven_inbox`` wires all of it against a started application.  The
process entry point is ``scr/raven_inbox.py`` (``python -m scr.raven_inbox``),
outside ``scr.integrations`` so that importing ``scr.main`` there closes no
package cycle.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import anyio
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from scr.shared.account_epoch_evidence import message_account_epoch
from scr.shared.retirement_http_admission import retirement_http_enabled
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.raven_inbox_cursor import SqlAlchemyInboxCursorStore
from scr.integrations.frappe_rest.composition import RavenIntegration, raven_integration_for
from scr.integrations.frappe_rest.inbox import (
    FileCourse,
    FileStaging,
    FileState,
    InboxAcceptance,
    InboxQuestion,
    OpenAnswerJob,
    RavenInboxPoller,
    RavenInboxReconciler,
    RavenInboxService,
)
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.reply_threads import ReplyThreads
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from scr.integrations.library_api import (
    LibraryApiService,
    StudentFiles,
    library_error_http,
    resolve_library_actor_for_owner,
    student_file_media_type,
)
from scr.integrations.raven_chat_service import accept_native_job
from scr.integrations.assistant_commands import parse_assistant_command
from scr.integrations.raven_job_contract import RavenJobRequest, deterministic_job_id, deterministic_reply_id
from scr.integrations.raven_job_service import inherit_native_course_selection, load_native_course_selection
from scr.shared.question_rate_limit import QuestionRateLimitSettings
from scr.stores.library.contracts import canonical_lms_course_ref

__all__ = [
    "LibraryInboxFileIntake",
    "NativeAnsweredQuestions",
    "NativeAnswerJobsAdapter",
    "NativeJobInboxAcceptor",
    "RavenInboxRuntime",
    "build_raven_inbox",
]

LOGGER = logging.getLogger("rag.raven.inbox")

#: The internal request's path: never routed, only visible in diagnostics.
_INTERNAL_PATH = "/internal/raven-inbox"
#: Acceptance answers that end the question at this revision.
_SKIP_STATUSES = frozenset({400, 403, 404, 409, 422})
#: A refusal's ``detail`` is a log reason only when it is already a code label.
_REFUSAL_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _refusal_code(error: HTTPException) -> str:
    """The acceptance refusal as a code label (``native_source_conflict``), else ``http_<status>``.

    ``accept_native_job`` names its refusals with code labels; any other
    ``detail`` (a dict, free text) never reaches the log or the report.
    """

    detail = error.detail
    if isinstance(detail, str) and _REFUSAL_CODE.fullmatch(detail):
        return detail
    return f"http_{int(error.status_code)}"


def _application_request(app: Any) -> Request:
    """A request object that carries the application and nothing else.

    ``accept_native_job`` reads only ``request.app.state``; the inbox has no
    HTTP request, so none of a caller's headers, client or body exist here.
    """

    return Request({
        "type": "http", "app": app, "method": "POST", "path": _INTERNAL_PATH, "raw_path": _INTERNAL_PATH.encode(),
        "query_string": b"", "headers": [], "scheme": "http", "server": None, "client": None, "state": {},
    })


class NativeJobInboxAcceptor:
    """``InboxQuestionAcceptor`` over the existing ``accept_native_job`` use case.

    R5 (2026-11-05): before a new question is accepted, the student's
    questions of the window on both channels are counted
    (``RagChatJobRepository.count_student_questions_since``); at the limit
    the question is skipped with status 429 and the limit's fixed notice.  A
    course command is not a question, and a question whose job already exists
    (a re-read after a restart) is not a new one: neither is counted or refused.
    """

    def __init__(
        self, app: Any, *, rate_limit: QuestionRateLimitSettings | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._app = app
        self._rate_limit = rate_limit
        self._clock = clock

    async def accept(self, question: InboxQuestion) -> InboxAcceptance:
        protected = retirement_http_enabled({'app': self._app})
        if protected and getattr(self._app.state, 'retirement_http_barrier', None) is None:
            return InboxAcceptance('retry', reason='identity_unavailable')
        if question.parent_channel_id is not None and not protected:
            try:
                await _seed_thread_courses(
                    self._app, owner_user_id=question.owner_user_id, channel_id=question.channel_id,
                    parent_channel_id=question.parent_channel_id,
                )
            except ValueError:
                return InboxAcceptance("skipped", reason="invalid_thread")
            except Exception as error:  # noqa: BLE001 - the store is unavailable: try this question again later
                LOGGER.warning("raven_inbox_thread_seed_failed error_type=%s", type(error).__name__)
                return InboxAcceptance("retry", reason="thread_seed_unavailable")
        try:
            payload = RavenJobRequest(
                owner_user_id=question.owner_user_id,
                channel_id=question.channel_id,
                question_message_id=question.message_id,
                source_revision=question.source_revision,
                question=question.question,
                image_attachment_ids=question.image_attachment_ids,
                # B9: the answer waits for the files sent with the question.
                pending_file_keys=question.pending_file_keys,
            )
        except ValidationError:
            return InboxAcceptance("skipped", reason="invalid_question")
        if self._rate_limit is not None and parse_assistant_command(question.question) is None:
            try:
                over = await anyio.to_thread.run_sync(lambda: self._over_limit(question))
            except Exception as error:  # noqa: BLE001 - the job store is unavailable: try this question again later
                LOGGER.warning("raven_inbox_rate_count_failed error_type=%s", type(error).__name__)
                return InboxAcceptance("retry", reason="rate_count_unavailable")
            if over:
                return InboxAcceptance("skipped", reason="rate_limited", status=429, notice=self._rate_limit.notice())
        try:
            accepted = await accept_native_job(payload, _application_request(self._app))
        except HTTPException as error:
            reason = _refusal_code(error)
            if error.status_code in _SKIP_STATUSES:
                return InboxAcceptance("skipped", reason=reason, status=error.status_code)
            retry = (error.headers or {}).get("Retry-After", "1")
            return InboxAcceptance(
                "retry", reason=reason, retry_after_seconds=int(retry) if retry.isdigit() else 1
            )
        return InboxAcceptance(
            "accepted", reply_key=str(accepted.reply_message_id), job_state=str(accepted.status),
            job_id=str(accepted.job_id),
        )


    def _over_limit(self, question: InboxQuestion) -> bool:
        """Whether this new question would pass the student's limit (R5)."""

        limit = self._rate_limit
        assert limit is not None
        site = self._app.state.raven_chat_settings.site
        job_id = deterministic_job_id(site, question.channel_id, question.message_id, question.source_revision)
        with self._app.state.raven_chat_session_factory() as session:
            jobs = RagChatJobRepository(session)
            if jobs.answer_job_exists(job_id=job_id):
                return False
            recent = jobs.count_student_questions_since(
                owner_user_id=question.owner_user_id,
                since=self._clock() - timedelta(seconds=limit.window_seconds),
            )
        return recent >= limit.limit_per_window


async def _seed_thread_courses(app: Any, *, owner_user_id: str, channel_id: str, parent_channel_id: str,
                               identity_epoch: str | None = None) -> Any:
    """A thread's chosen courses, seeded from its parent DM (M13 T16 ``inherit_native_course_selection``)."""

    session_factory = app.state.raven_chat_session_factory
    site = app.state.raven_chat_settings.site
    return await anyio.to_thread.run_sync(lambda: inherit_native_course_selection(
        session_factory, owner_user_id=owner_user_id, site=site, channel_id=channel_id,
        parent_channel_id=parent_channel_id, identity_epoch=identity_epoch,
    ))


#: Library refusals of a staged file, as the inbox's ``FILE_REFUSAL_REASONS`` keys.
_STAGE_REFUSALS = {400: "unsupported", 403: "not_enrolled", 404: "failed", 409: "failed", 413: "too_large",
                   415: "unsupported", 422: "unsupported"}
#: Index failure codes the student can act on; every other failure reads as "failed".
#: B4: the library's ``LibraryConflictCode`` names why indexing refused a file.
_STATE_REASONS = {
    "no_context": "no_text", "library_contract": "unsupported",
    "no_indexable_text": "no_text", "document_unsupported": "unsupported",
    "source_metadata_invalid": "unsupported", "document_too_large": "too_large",
}


class LibraryInboxFileIntake:
    """``InboxFileIntake`` over ``library_api.StudentFiles`` (W6, 2026-11-05).

    * ``course``: the conversation's chosen courses (a thread's, seeded from
      its DM); exactly one menu line, expanded to its library course the way
      the mobile course menu names it (``canonical_lms_course_ref`` of its
      LMS course, else its single ``course_ref``).
    * ``stage``: ``StudentFiles.stage`` -- type, size and idempotency checks,
      the index queue -- as the student's own private file.
    * ``state``: ``StudentFiles.state_by_key`` under the same key.

    The library's refusals become reasons; an outage becomes ``retry``.
    """

    requires_creation_evidence = True

    def __init__(self, app: Any) -> None:
        self._app = app

    async def course(self, *, owner_user_id: str, channel_id: str, parent_channel_id: str | None,
                     message_created_at: datetime | None = None) -> FileCourse:
        if getattr(self._app.state, "rag_library_runtime", None) is None:
            return FileCourse("retry")
        try:
            epoch = await anyio.to_thread.run_sync(lambda: message_account_epoch(
                self._app, owner_user_id=owner_user_id, message_created_at=message_created_at))
            if parent_channel_id is not None:
                state = await _seed_thread_courses(
                    self._app, owner_user_id=owner_user_id, channel_id=channel_id, parent_channel_id=parent_channel_id,
                    identity_epoch=epoch,
                )
            else:
                session_factory = self._app.state.raven_chat_session_factory
                site = self._app.state.raven_chat_settings.site
                state = await anyio.to_thread.run_sync(lambda: load_native_course_selection(
                    session_factory, owner_user_id=owner_user_id, site=site, channel_id=channel_id, identity_epoch=epoch,
                ))
        except Exception as error:  # noqa: BLE001 - the chat store is unavailable
            LOGGER.warning("raven_inbox_file_course_unreadable error_type=%s", type(error).__name__)
            return FileCourse("retry")
        selected = tuple(state.selected)
        if not selected:
            return FileCourse("none")
        if len(selected) > 1:
            return FileCourse("many")
        outcome = await self._library(owner_user_id, lambda resolved: LibraryApiService(
            resolved.runtime).management.list_selectable_courses(actor=resolved.actor))
        if isinstance(outcome, _LibraryFailure):
            return FileCourse("denied" if outcome.reason == "not_enrolled" else "retry")
        line = next((item for item in outcome if item.ref == selected[0]), None)
        if line is None:
            return FileCourse("none")  # the chosen course is no longer selectable: choose again
        if line.lms_course:
            return FileCourse("chosen", canonical_lms_course_ref(line.lms_course))
        if len(line.course_refs) == 1:
            return FileCourse("chosen", line.course_refs[0])
        return FileCourse("many")

    async def stage(
        self, *, owner_user_id: str, course_ref: str, filename: str, content: bytes, idempotency_key: str,
    ) -> FileStaging:
        content_type = student_file_media_type(filename)
        if content_type is None:
            return FileStaging("refused", "unsupported")
        outcome = await self._library(owner_user_id, lambda resolved: StudentFiles(resolved.runtime).stage(
            actor=resolved.actor, course_ref=course_ref, filename=filename, content_type=content_type,
            content=content, idempotency_key=idempotency_key,
        ))
        if isinstance(outcome, _LibraryFailure):
            return FileStaging("retry") if outcome.reason is None else FileStaging("refused", outcome.reason)
        return FileStaging("accepted")

    async def state(self, *, owner_user_id: str, idempotency_key: str) -> FileState:
        outcome = await self._library(owner_user_id, lambda resolved: StudentFiles(resolved.runtime).state_by_key(
            actor=resolved.actor, idempotency_key=idempotency_key))
        if isinstance(outcome, _LibraryFailure):
            return FileState("retry")
        if outcome is None:
            return FileState("missing")
        if outcome.status == "failed":
            return FileState("failed", _STATE_REASONS.get(outcome.failure_code or "", "failed"))
        return FileState("ready" if outcome.status == "ready" else "processing")

    async def _library(self, owner_user_id: str, call: Callable[[Any], Any]) -> Any:
        """Run one library call as the student; a refusal or an outage comes back as ``_LibraryFailure``."""

        try:
            resolved = await resolve_library_actor_for_owner(_application_request(self._app), owner_user_id=owner_user_id)
        except HTTPException as error:
            return _LibraryFailure("not_enrolled" if error.status_code == 403 else None)
        try:
            return await run_in_threadpool(call, resolved)
        except HTTPException as error:
            status = error.status_code
        except Exception as error:  # noqa: BLE001 - the library's typed errors, mapped once
            status = library_error_http(error).status_code
        return _LibraryFailure(_STAGE_REFUSALS.get(status))


@dataclass(frozen=True, slots=True)
class _LibraryFailure:
    """A library call that did not answer: ``reason`` is a refusal key, ``None`` an outage (retry)."""

    reason: str | None


class NativeAnswerJobsAdapter:
    """``OpenAnswerJobs`` over ``RagChatJobRepository`` for one site."""

    def __init__(self, session_factory: Callable[[], Any], *, site: str) -> None:
        self._session_factory = session_factory
        self._site = site

    def list_open(self, *, accepted_before: datetime, limit: int) -> Sequence[OpenAnswerJob]:
        with self._session_factory() as session:
            rows = RagChatJobRepository(session).list_open_native_answers(
                site=self._site, accepted_before=accepted_before, limit=limit
            )
        return self._jobs(rows)

    def list_silent_failures(self, *, completed_after: datetime, limit: int) -> Sequence[OpenAnswerJob]:
        with self._session_factory() as session:
            rows = RagChatJobRepository(session).list_silent_native_failures(
                site=self._site, completed_after=completed_after, limit=limit
            )
        return self._jobs(rows)

    @staticmethod
    def _jobs(rows: Sequence[Any]) -> list[OpenAnswerJob]:
        return [
            OpenAnswerJob(
                job_id=str(row.job_id),
                owner_user_id=row.owner_user_id,
                channel_id=row.channel_id,
                question_message_id=row.question_message_id,
                source_revision=row.source_revision,
                reply_key=str(deterministic_reply_id(row.site, row.channel_id, row.question_message_id, row.source_revision)),
                state=row.state,
                failure_kind=row.failure_kind,
                owner_identity_epoch=getattr(row, "owner_identity_epoch", None),
            )
            for row in rows
        ]

    def list_waiting_for_model(self, *, limit: int) -> Sequence[OpenAnswerJob]:
        with self._session_factory() as session:
            rows = RagChatJobRepository(session).list_native_answers_waiting_for_model(site=self._site, limit=limit)
        return self._jobs(rows)

    def is_waiting_for_model(self, *, job_id: str) -> bool:
        with self._session_factory() as session:
            return RagChatJobRepository(session).is_waiting_for_model(job_id=UUID(job_id))

    def cancel_for_deleted_question(self, *, job_id: str) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).cancel_native_answer_for_deleted_source(job_id=UUID(job_id))


class NativeAnsweredQuestions:
    """``AnsweredQuestions`` over the answer jobs: the job id is deterministic in its question."""

    def __init__(self, session_factory: Callable[[], Any], *, site: str) -> None:
        self._session_factory = session_factory
        self._site = site

    def answered_in(self, *, channel_id: str, message_id: str, source_revision: int) -> bool:
        job_id = deterministic_job_id(self._site, channel_id, message_id, source_revision)
        with self._session_factory() as session:
            return RagChatJobRepository(session).answer_job_exists(job_id=job_id)


@dataclass
class RavenInboxRuntime:
    poller: RavenInboxPoller
    reconciler: RavenInboxReconciler
    service: RavenInboxService


def build_raven_inbox(
    app: Any,
    *,
    integration: RavenIntegration | None = None,
    settings: RavenInboxSettings | None = None,
    owner: str | None = None,
    rate_limit: QuestionRateLimitSettings | None = None,
) -> RavenInboxRuntime:
    """Wire the inbox against a started application (its lifespan has run).

    ``rate_limit`` defaults to the environment's (``RAVEN_STUDENT_RATE_*``),
    read here once, at the edge.
    """

    integration = integration if integration is not None else raven_integration_for(app)
    if integration.mode != "rest":
        raise RuntimeError("the Raven inbox runs only with RAVEN_INTEGRATION_MODE=rest")
    settings = settings if settings is not None else integration.inbox_settings
    chat_settings = getattr(app.state, "raven_chat_settings", None)
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    if chat_settings is None or session_factory is None:
        raise RuntimeError("the Raven inbox requires the configured native chat runtime")
    barrier = getattr(app.state, "retirement_http_barrier", None)
    if retirement_http_enabled({'app': app}):
        provider = getattr(app.state, 'account_epoch_evidence', None)
        if barrier is None or not callable(getattr(provider, 'account_evidence', None)):
            raise RuntimeError('inbox identity admission unavailable')
    client = integration.rest_client()
    from scr.integrations.frappe_rest.inbox_identity_barrier import InboxIdentityBarrier
    identity_barrier = (InboxIdentityBarrier(barrier=barrier, identity_client=integration.admission_identity_client(),
                                             site=chat_settings.site) if barrier is not None else None)
    poller = RavenInboxPoller(
        client=client,
        reader=FrappeRestRavenReader(client),
        acceptor=NativeJobInboxAcceptor(app, rate_limit=rate_limit if rate_limit is not None
                                        else QuestionRateLimitSettings.from_environment(os.environ)),
        publisher=integration.reply_publisher(),
        cursor_store=SqlAlchemyInboxCursorStore(session_factory),
        settings=settings,
        site=chat_settings.site,
        owner=owner,
        identity_barrier=identity_barrier,
        file_intake=LibraryInboxFileIntake(app),
        reply_threads=ReplyThreads(
            client,
            answered=NativeAnsweredQuestions(session_factory, site=chat_settings.site),
            is_command=lambda text: parse_assistant_command(text) is not None,
        ),
    )
    reconciler = RavenInboxReconciler(
        poller=poller,
        jobs=NativeAnswerJobsAdapter(session_factory, site=chat_settings.site),
        client=client,
        settings=settings,
    )
    return RavenInboxRuntime(
        poller=poller, reconciler=reconciler, service=RavenInboxService(poller=poller, reconciler=reconciler, settings=settings)
    )
