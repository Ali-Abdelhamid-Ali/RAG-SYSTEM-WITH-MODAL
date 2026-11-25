"""Two-step reply delivery to Raven over the standard REST API (WS1).

The deleted bridge took one signed callback (``RavenBridgeDeliveryClient.
deliver(RavenDeliveryCallback) -> RavenDeliveryReceipt``) and inserted the
reply itself.  Without a bench app the assistant account writes the reply:

1. ``post_placeholder``: ``send_message`` a short "⏳" reply to the question
   (``is_reply=1``, ``linked_message`` = the question), tagged in
   ``json_content`` with our deterministic ``reply_key``.  Idempotent: when a
   reply with that key already exists it is returned instead of a new one.
   The question that roots a thread (the thread is named after it) lives in
   the parent DM, and Raven links a reply only within one channel, so its
   reply in the thread is posted unlinked (2026-11-09, ``reply_threads``).
2. ``publish_final``: ``PUT`` the final HTML into that same message.  Only its
   owner (the assistant) can edit it, and Raven publishes ``message_edited``
   in realtime.

``RavenReplyPublisher`` is the port.  WS2 wires it into the dispatcher
(``frappe_rest/rest_delivery.py``) and into the inbox poller (the "⏳" right
after acceptance).  ``find_reply`` reads an existing reply without creating
one, for the "question edited or deleted" text a stale placeholder gets.
"""

from __future__ import annotations

import html
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import anyio

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import (
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.parsing import FrappeValueError, required_name

__all__ = [
    "REPLY_KEY_FIELD",
    "FrappeRestReplyPublisher",
    "PublishedReply",
    "ReplyReservation",
    "ReplyReservationStore",
    "RavenReplyError",
    "RavenReplyPublisher",
    "RavenReplyTerminal",
    "RavenReplyUnavailable",
    "plain_text_to_raven_html",
]

#: The ``json_content`` key that carries our idempotency key on a reply.
REPLY_KEY_FIELD = "rag_reply_key"
_MAX_EXISTING_REPLIES = 20


class RavenReplyError(RuntimeError):
    """Base delivery error; fixed text only."""


class RavenReplyUnavailable(RavenReplyError):
    """Transient: retry the same step later; nothing was decided."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class RavenReplyTerminal(RavenReplyError):
    """Permanent: the channel, question or reply is gone or not ours."""


@dataclass(frozen=True, slots=True)
class PublishedReply:
    """The Raven message that carries (or will carry) the answer."""

    message_id: str
    channel_id: str


@dataclass(frozen=True)
class ReplyReservation:
    created: bool
    message_id: str | None
    final_started: bool


class ReplyReservationStore(Protocol):
    """One durable reservation and one cross-process writer per exact key."""

    def hold(self, *, key: str, site: str, channel_id: str) -> AbstractContextManager[ReplyReservation]: ...
    def record_sent(self, *, key: str, message_id: str) -> None: ...
    def mark_final(self, *, key: str) -> None: ...
    def discard_unsent(self, *, key: str) -> None: ...


@runtime_checkable
class RavenReplyPublisher(Protocol):
    """Port: put one answer under one question, in two idempotent steps."""

    async def post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply: ...

    async def publish_final(self, *, reply: PublishedReply, text_html: str) -> PublishedReply: ...

    async def publish_notice(self, *, reply: PublishedReply, reply_key: str, text_html: str) -> bool: ...

    async def find_reply(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply | None: ...

    async def close(self) -> None: ...


def plain_text_to_raven_html(text: str) -> str:
    """Escape plain text into ``<p>`` paragraphs with ``<br>`` line breaks."""

    paragraphs = [part for part in text.replace("\r\n", "\n").split("\n\n") if part.strip()]
    return "".join(
        "<p>" + "<br>".join(html.escape(line, quote=False) for line in part.split("\n")) + "</p>"
        for part in paragraphs
    )


@contextmanager
def _as_reply_errors() -> Iterator[None]:
    try:
        yield
    except FrappeUnavailable as error:
        raise RavenReplyUnavailable(
            "Frappe REST is unavailable", retry_after_seconds=error.retry_after_seconds
        ) from None
    except (FrappeNotFound, FrappePermissionDenied):
        raise RavenReplyTerminal("the reply target is gone or not the assistant's") from None
    except FrappeRestError:
        raise RavenReplyUnavailable("Frappe REST rejected the reply") from None
    except (FrappeValueError, ValueError, TypeError, KeyError):
        raise RavenReplyUnavailable("Frappe REST returned an invalid reply") from None


class FrappeRestReplyPublisher:
    """Two-step delivery; production injects the shared MariaDB reservation.

    The unique reply_key is committed as reserved BEFORE the one send attempt.
    Inbox and dispatcher hold the same connection-scoped MariaDB lock through
    each Raven write. A sent reservation retains Message.name. After a crash or
    ambiguous response a reserved key is searched, with exact-key pagination,
    before anything else. If absent it remains reserved and delivery is retried
    WITHOUT another send: delayed Raven commits cannot create a second reply.
    Explicit HTTP 429 rejection is a negative acknowledgement: its unused
    reservation is discarded so the scheduled Retry-After attempt may send.
    Thus participating writers make at most one potentially committing send per
    key, including restarts; this is not guaranteed exactly-once delivery. A crash before send
    or an unreadable/missing reply can require operator reconciliation. Raven
    uniqueness and availability cannot both be guaranteed without changing Raven.
    The guarantee assumes the DB lock connection survives the remote operation;
    a partition that loses that connection while an old Raven PUT is in flight
    cannot fence that PUT at Raven. External writers are outside this protocol.

    Final intent is durable before its PUT and notices use the same lock, so a
    late reconciler cannot replace a participating writer's final answer. The
    optional store is only for standalone adapters/tests; production composition
    supplies it on both paths.
    """

    def __init__(self, client: FrappeRestClient, *, reservations: ReplyReservationStore | None = None) -> None:
        self._client = client
        self._reservations = reservations
        self._assistant = client.settings.assistant_user
        self._placeholder_html = plain_text_to_raven_html(client.settings.placeholder_text)

    async def post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply:
        return await anyio.to_thread.run_sync(
            lambda: self._post_placeholder(
                channel_id=channel_id, question_message_id=question_message_id, reply_key=reply_key
            )
        )

    async def publish_final(self, *, reply: PublishedReply, text_html: str) -> PublishedReply:
        return await anyio.to_thread.run_sync(lambda: self._publish_final(reply=reply, text_html=text_html))

    async def publish_notice(self, *, reply: PublishedReply, reply_key: str, text_html: str) -> bool:
        return await anyio.to_thread.run_sync(
            lambda: self._publish_notice(reply=reply, reply_key=reply_key, text_html=text_html)
        )

    async def find_reply(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply | None:
        return await anyio.to_thread.run_sync(
            lambda: self._find_reply(channel_id=channel_id, question_message_id=question_message_id, reply_key=reply_key)
        )

    async def close(self) -> None:
        self._client.close()

    def _find_reply(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply | None:
        with _as_reply_errors():
            return self._existing_reply(
                channel=required_name(channel_id), question=required_name(question_message_id), key=required_name(reply_key)
            )

    def _post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply:
        with _as_reply_errors():
            channel = required_name(channel_id)
            question = required_name(question_message_id)
            key = required_name(reply_key)
            with self._hold(key, channel) as reservation:
                if reservation is not None and reservation.message_id:
                    return PublishedReply(message_id=reservation.message_id, channel_id=channel)
                try:
                    existing = self._existing_reply(channel=channel, question=question, key=key)
                except Exception:
                    # Only reads happened on this path. A newly created
                    # reservation is safe to discard; an old ambiguous one is not.
                    if reservation is not None and reservation.created:
                        self._reservations.discard_unsent(key=key)
                    raise
                if existing is not None:
                    self._record_sent(key, existing.message_id)
                    return existing
                if reservation is not None and not reservation.created:
                    raise RavenReplyUnavailable("an ambiguous reply reservation needs reconciliation")
                try:
                    message = self._client.send_message(
                        channel, self._placeholder_html,
                        linked_message=_reply_link(channel=channel, question=question),
                        json_content={REPLY_KEY_FIELD: key},
                    )
                except FrappeUnavailable as error:
                    if reservation is not None and reservation.created and error.status == 429:
                        self._reservations.discard_unsent(key=key)
                    raise
                name = required_name(message.get("name"))
                self._record_sent(key, name)
                return PublishedReply(message_id=name, channel_id=channel)

    def _hold(self, key: str, channel: str) -> AbstractContextManager[ReplyReservation | None]:
        if self._reservations is None:
            return nullcontext(None)
        return self._reservations.hold(key=key, site=self._client.settings.base_url, channel_id=channel)

    def _record_sent(self, key: str, name: str) -> None:
        if self._reservations is not None:
            self._reservations.record_sent(key=key, message_id=name)

    def _publish_notice(self, *, reply: PublishedReply, reply_key: str, text_html: str) -> bool:
        with _as_reply_errors(), self._hold(required_name(reply_key), reply.channel_id) as reservation:
            if reservation is not None and reservation.final_started:
                return False
            document = self._client.get_message(required_name(reply.message_id))
            if document.get("content", "").strip() != self._client.settings.placeholder_text.strip():
                return False
            self._edit(reply, text_html)
            return True

    def _publish_final(self, *, reply: PublishedReply, text_html: str) -> PublishedReply:
        if not isinstance(text_html, str) or not text_html.strip():
            raise RavenReplyTerminal("the final reply is empty")
        with _as_reply_errors():
            if self._reservations is None:
                self._edit(reply, text_html)
                return reply
            document = self._client.get_message(required_name(reply.message_id))
            key = _reply_key(document.get("json"))
            if key is None:
                raise RavenReplyTerminal("the reply lacks its delivery key")
            with self._hold(key, reply.channel_id):
                self._reservations.mark_final(key=key)
                self._edit(reply, text_html)
            return reply

    def _edit(self, reply: PublishedReply, text_html: str) -> None:
        document = self._client.edit_message(required_name(reply.message_id), text_html)
        if document.get("name") != reply.message_id or document.get("channel_id") != reply.channel_id:
            raise RavenReplyTerminal("Frappe edited another message")

    def _existing_reply(self, *, channel: str, question: str, key: str) -> PublishedReply | None:
        link = _reply_link(channel=channel, question=question)
        filters = [
            ("channel_id", "=", channel),
            ("linked_message", "=", link) if link is not None else ("linked_message", "is", "not set"),
            ("owner", "=", self._assistant),
        ]
        last_name: str | None = None
        for _ in range(self._client.settings.reply_scan_max_pages):
            page_filters = filters + ([("name", ">", last_name)] if last_name else [])
            rows = self._client.list_messages(
                filters=page_filters, fields=("name", "json"), order_by="name asc", limit=_MAX_EXISTING_REPLIES,
            )
            for row in rows:
                if _reply_key(row.get("json")) == key:
                    return PublishedReply(message_id=required_name(row.get("name")), channel_id=channel)
            if len(rows) < _MAX_EXISTING_REPLIES:
                return None
            next_name = required_name(rows[-1].get("name"))
            if last_name is not None and next_name <= last_name:
                raise RavenReplyUnavailable("Frappe reply scan did not advance")
            last_name = next_name
        raise RavenReplyUnavailable("Frappe reply scan limit reached")


def _reply_link(*, channel: str, question: str) -> str | None:
    """The message a reply links to: the question, unless the question roots this thread.

    Raven names a thread after its root message, and refuses a link to a
    message of another channel (``validate_linked_message``).
    """

    return None if question == channel else question


def _reply_key(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict):
        key = value.get(REPLY_KEY_FIELD)
        return key if isinstance(key, str) else None
    return None
