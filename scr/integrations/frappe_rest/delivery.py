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
from contextlib import contextmanager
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


@runtime_checkable
class RavenReplyPublisher(Protocol):
    """Port: put one answer under one question, in two idempotent steps."""

    async def post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> PublishedReply: ...

    async def publish_final(self, *, reply: PublishedReply, text_html: str) -> PublishedReply: ...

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
    """``RavenReplyPublisher`` with the assistant account; runs the sync client in a thread."""

    def __init__(self, client: FrappeRestClient) -> None:
        self._client = client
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
            existing = self._existing_reply(channel=channel, question=question, key=key)
            if existing is not None:
                return existing
            message = self._client.send_message(
                channel,
                self._placeholder_html,
                linked_message=_reply_link(channel=channel, question=question),
                json_content={REPLY_KEY_FIELD: key},
            )
            return PublishedReply(message_id=required_name(message.get("name")), channel_id=channel)

    def _publish_final(self, *, reply: PublishedReply, text_html: str) -> PublishedReply:
        if not isinstance(text_html, str) or not text_html.strip():
            raise RavenReplyTerminal("the final reply is empty")
        with _as_reply_errors():
            document = self._client.edit_message(required_name(reply.message_id), text_html)
            if document.get("name") != reply.message_id or document.get("channel_id") != reply.channel_id:
                raise RavenReplyTerminal("Frappe edited another message")
            return reply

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
