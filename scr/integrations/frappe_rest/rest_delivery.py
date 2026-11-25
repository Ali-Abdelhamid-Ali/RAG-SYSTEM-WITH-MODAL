"""The dispatcher's delivery client in ``RAVEN_INTEGRATION_MODE=rest`` (WS2).

It has the shape of ``RavenBridgeDeliveryClient`` -- ``deliver(payload) ->
receipt`` and ``close()`` -- so the dispatcher's fences, leases, retries and
receipts run unchanged.  It joins three existing pieces and holds no business
rule of its own, which is why it lives in the composition root:

1. **Revalidate the question** with ``RavenNativeJobLifecycle.
   revalidate_delivery_source`` over the REST source adapter (the role of the
   deleted bridge's digest check): the question must still exist, still be
   the student's, and still have the accepted text and revision.
2. **Find or post the "⏳" reply** (``RavenReplyPublisher.post_placeholder``,
   idempotent by the job's deterministic reply id).
3. **Replace its text** with the stored answer as escaped HTML
   (``plain_text_to_raven_html``).  The stored answer already ends with the
   server's «📚 المصادر» block (M13 T20), so the sources line goes with it.
   ``present_text`` runs on the stored text first: the bidi isolation of an
   Arabic answer (``scr.shared.bidi``, ``RAVEN_BIDI_ISOLATION_ENABLED``), so
   the stored answer itself never carries the marks.

Errors keep the dispatcher's meaning: ``RavenDeliveryError`` is retried later,
``RavenDeliveryTerminal`` (question gone) and ``RavenDeliveryStaleSource``
(question edited) end the attempt.  On those two the placeholder, if one was
posted, gets the fixed "edited or deleted" text, best effort.

Raven names a new message itself, so the receipt carries Frappe's name in
``raven_reply_message_id`` and echoes the requested reply id in
``requested_reply_message_id``; ``assigns_reply_names`` tells the dispatcher
to check the echo instead of name equality.  The failure notice goes through
the same ``deliver``, so it replaces the placeholder too.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Any, Callable, Protocol

import anyio

from scr.integrations.frappe_rest.delivery import (
    RavenReplyPublisher,
    RavenReplyTerminal,
    RavenReplyUnavailable,
    plain_text_to_raven_html,
)
from scr.integrations.raven_job_contract import (
    RavenDeliveryCallback,
    RavenDeliveryError,
    RavenDeliveryReceipt,
    RavenDeliveryStaleSource,
    RavenDeliveryTerminal,
)
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceConflict,
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
)
from scr.stores.access import StudentAccessContext
from scr.shared.lms_access import parse_lms_groups
from scr.integrations.frappe_rest.identity import StudentDirectoryDenied, StudentDirectoryUnavailable

__all__ = ["RestRavenDeliveryClient"]

LOGGER = logging.getLogger("rag.raven.delivery")


class LessonAuthorizer(Protocol):
    def authorize_lms_lessons_fresh(
        self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]
    ) -> frozenset[str]: ...


class RestRavenDeliveryClient:
    """``deliver`` = revalidate, placeholder, final edit (see the module docstring)."""

    #: Raven assigns the reply's name; the dispatcher checks the echoed key.
    assigns_reply_names = True

    def __init__(
        self,
        *,
        source_adapter: RavenNativeSourceAdapter,
        publisher: RavenReplyPublisher,
        superseded_text: str,
        present_text: Callable[[str], str] | None = None,
        lesson_authorizer: LessonAuthorizer | None = None,
    ) -> None:
        # Only ``revalidate_delivery_source`` is used; acceptance is the API's.
        self._lifecycle = RavenNativeJobLifecycle(source_adapter=source_adapter, job_service=None)
        self._publisher = publisher
        self._lesson_authorizer = lesson_authorizer
        #: The presentation edge's last text step (bidi isolation); identity when unset.
        self._present = present_text if present_text is not None else (lambda text: text)
        self._superseded_html = plain_text_to_raven_html(self._present(superseded_text))

    async def deliver(self, payload: RavenDeliveryCallback) -> RavenDeliveryReceipt:
        reply_key = str(payload.reply_message_id)
        await self._revalidate(payload, reply_key=reply_key)
        await self._revalidate_lessons(payload)
        try:
            reply = await self._publisher.post_placeholder(
                channel_id=payload.channel_id, question_message_id=payload.question_message_id, reply_key=reply_key
            )
            await self._publisher.publish_final(reply=reply, text_html=plain_text_to_raven_html(self._present(payload.reply)))
        except RavenReplyUnavailable as error:
            raise RavenDeliveryError("Raven REST reply is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except RavenReplyTerminal:
            raise RavenDeliveryTerminal("Raven REST reply target is gone") from None
        return RavenDeliveryReceipt(
            job_id=payload.job_id, raven_reply_message_id=reply.message_id, requested_reply_message_id=reply_key
        )

    async def _revalidate_lessons(self, payload: RavenDeliveryCallback) -> None:
        for group in parse_lms_groups(payload.lms_source_lessons):
            if self._lesson_authorizer is None:
                raise RavenDeliveryError("LMS lesson authorization is unavailable")
            try:
                allowed = await anyio.to_thread.run_sync(partial(
                    self._lesson_authorizer.authorize_lms_lessons_fresh,
                    owner_user_id=payload.owner_user_id, course=group.course, lessons=group.lessons,
                ))
            except StudentDirectoryDenied:
                raise RavenDeliveryTerminal("LMS lesson access was denied") from None
            except StudentDirectoryUnavailable:
                raise RavenDeliveryError("LMS lesson authorization is unavailable") from None
            if not set(group.lessons).issubset(allowed):
                raise RavenDeliveryTerminal("LMS lesson access was denied")

    async def close(self) -> None:
        # The shared Frappe client is closed with the integration's ports.
        return None

    async def _revalidate(self, payload: RavenDeliveryCallback, *, reply_key: str) -> None:
        call: Any = partial(
            self._lifecycle.revalidate_delivery_source,
            access=StudentAccessContext(user_id=payload.owner_user_id, role="student", course_offering_ids=()),
            channel_id=payload.channel_id,
            message_id=payload.question_message_id,
            expected_digest=payload.question_digest,
            expected_revision=payload.source_revision,
        )
        try:
            await anyio.to_thread.run_sync(call)
        except RavenNativeSourceUnavailable as error:
            raise RavenDeliveryError("Raven REST source is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except RavenNativeSourceConflict:
            await self._supersede(payload, reply_key=reply_key)
            raise RavenDeliveryStaleSource("Raven source changed after acceptance") from None
        except RavenNativeSourceDenied:
            await self._supersede(payload, reply_key=reply_key)
            raise RavenDeliveryTerminal("Raven source is no longer deliverable") from None

    async def _supersede(self, payload: RavenDeliveryCallback, *, reply_key: str) -> None:
        """Replace a posted "⏳" with the fixed superseded text; never raises."""

        try:
            reply = await self._publisher.find_reply(
                channel_id=payload.channel_id, question_message_id=payload.question_message_id, reply_key=reply_key
            )
            if reply is not None:
                await self._publisher.publish_final(reply=reply, text_html=self._superseded_html)
        except Exception as error:  # noqa: BLE001 - best effort; the job outcome is already decided
            LOGGER.warning("raven_rest_supersede_failed error_type=%s", type(error).__name__)
