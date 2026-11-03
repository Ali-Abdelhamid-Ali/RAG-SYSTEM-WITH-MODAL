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

``build_raven_inbox`` wires all of it against a started application.  The
process entry point is ``scr/raven_inbox.py`` (``python -m scr.raven_inbox``),
outside ``scr.integrations`` so that importing ``scr.main`` there closes no
package cycle.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.raven_inbox_cursor import SqlAlchemyInboxCursorStore
from scr.integrations.frappe_rest.composition import RavenIntegration, raven_integration_for
from scr.integrations.frappe_rest.inbox import (
    InboxAcceptance,
    InboxQuestion,
    OpenAnswerJob,
    RavenInboxPoller,
    RavenInboxReconciler,
    RavenInboxService,
)
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from scr.integrations.raven_chat_service import accept_native_job
from scr.integrations.raven_job_contract import RavenJobRequest, deterministic_reply_id

__all__ = [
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
    """``InboxQuestionAcceptor`` over the existing ``accept_native_job`` use case."""

    def __init__(self, app: Any) -> None:
        self._app = app

    async def accept(self, question: InboxQuestion) -> InboxAcceptance:
        try:
            payload = RavenJobRequest(
                owner_user_id=question.owner_user_id,
                channel_id=question.channel_id,
                question_message_id=question.message_id,
                source_revision=question.source_revision,
                question=question.question,
                image_attachment_ids=question.image_attachment_ids,
            )
        except ValidationError:
            return InboxAcceptance("skipped", reason="invalid_question")
        try:
            accepted = await accept_native_job(payload, _application_request(self._app))
        except HTTPException as error:
            if error.status_code in _SKIP_STATUSES:
                return InboxAcceptance("skipped", reason=str(error.detail)[:64], status=error.status_code)
            retry = (error.headers or {}).get("Retry-After", "1")
            return InboxAcceptance(
                "retry", reason=str(error.detail)[:64], retry_after_seconds=int(retry) if retry.isdigit() else 1
            )
        return InboxAcceptance(
            "accepted", reply_key=str(accepted.reply_message_id), job_state=str(accepted.status)
        )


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
            )
            for row in rows
        ]

    def cancel_for_deleted_question(self, *, job_id: str) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).cancel_native_answer_for_deleted_source(job_id=UUID(job_id))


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
) -> RavenInboxRuntime:
    """Wire the inbox against a started application (its lifespan has run)."""

    integration = integration if integration is not None else raven_integration_for(app)
    if integration.mode != "rest":
        raise RuntimeError("the Raven inbox runs only with RAVEN_INTEGRATION_MODE=rest")
    settings = settings if settings is not None else integration.inbox_settings
    chat_settings = getattr(app.state, "raven_chat_settings", None)
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    if chat_settings is None or session_factory is None:
        raise RuntimeError("the Raven inbox requires the configured native chat runtime")
    client = integration.rest_client()
    poller = RavenInboxPoller(
        client=client,
        reader=FrappeRestRavenReader(client),
        acceptor=NativeJobInboxAcceptor(app),
        publisher=integration.reply_publisher(),
        cursor_store=SqlAlchemyInboxCursorStore(session_factory),
        settings=settings,
        site=chat_settings.site,
        owner=owner,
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
