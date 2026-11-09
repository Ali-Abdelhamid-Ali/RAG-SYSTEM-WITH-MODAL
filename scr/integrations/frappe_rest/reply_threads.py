"""Answer each new DM question in a thread the assistant opens (2026-11-09, owner).

Raven shows a thread as a conversation of its own, and the backend already
treats one that way (W6: its own memory and chosen material, seeded from the
DM).  With ``RAVEN_INBOX_REPLY_IN_NEW_THREAD`` on, the inbox asks
``ReplyThreads.place`` where a question is answered before it is accepted:

* a question inside a thread stays there (``in_thread``);
* an assistant command (``/مواد``, ``/دروس`` ...) is answered in the DM
  (``command``): it changes the DM's choice, which every new thread inherits;
* a question already answered in the DM -- asked before the switch, or after
  a thread could not be opened -- stays in the DM (``answered_in_dm``), so a
  re-read never answers it twice;
* otherwise the assistant opens a thread on the message with Raven's own
  ``raven.api.threads.create_thread`` (``opened``) and the question is
  answered there: the job's channel is the thread, its parent the DM.

Raven names a thread after its root message, so a root re-read after the
thread exists (``is_thread`` set, ``modified`` moved) maps to the same thread
and the same job (``reused``).  A thread the student opened on a DM question
(its creator is the student) leaves that question in the DM
(``student_thread``): it was, or will be, answered there.  Frappe being
unreachable is retried later with the cursor held (``ThreadsUnavailable``);
any other refusal answers in the DM and is logged (``open_failed``).

No Raven change: the assistant account (``Raven User``) may create a
``Raven Channel``, and a thread of a DM has exactly the student and the
assistant as members, which ``FrappeRestRavenReader.prove_channel`` proves.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import anyio

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import FrappeRestError, FrappeUnavailable
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.frappe_rest.parsing import FrappeValueError, frappe_bool

__all__ = [
    "AnsweredQuestions",
    "Placement",
    "ReplyThreads",
    "ThreadPlacement",
    "ThreadsUnavailable",
]

LOGGER = logging.getLogger("rag.raven.inbox")

Placement = Literal["in_thread", "command", "answered_in_dm", "student_thread", "opened", "reused", "open_failed"]


@runtime_checkable
class AnsweredQuestions(Protocol):
    """Whether an answer job already exists for one question revision in one channel."""

    def answered_in(self, *, channel_id: str, message_id: str, source_revision: int) -> bool: ...


class ThreadsUnavailable(RuntimeError):
    """Frappe or the job store is unavailable: place this question again later."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True, slots=True)
class ThreadPlacement:
    """Where one question is answered: its job's channel and that channel's parent DM."""

    channel_id: str
    parent_channel_id: str | None
    placement: Placement


class ReplyThreads:
    """The thread policy of the inbox; see the module docstring."""

    def __init__(
        self,
        client: FrappeRestClient,
        *,
        answered: AnsweredQuestions,
        is_command: Callable[[str], bool],
    ) -> None:
        self._client = client
        self._answered = answered
        self._is_command = is_command
        self._assistant = client.settings.assistant_user
        #: thread id -> whether the assistant created it (a creator never changes).
        self._creators: TtlCache[str, bool] = TtlCache(
            ttl_seconds=client.settings.identity_cache_seconds, max_entries=client.settings.identity_cache_entries
        )

    async def place(
        self,
        *,
        row: Mapping[str, Any],
        channel_id: str,
        parent_channel_id: str | None,
        message_id: str,
        source_revision: int,
        text: str,
    ) -> ThreadPlacement:
        """Where the question ``message_id`` of ``channel_id`` is answered."""

        if parent_channel_id is not None:
            return ThreadPlacement(channel_id, parent_channel_id, "in_thread")
        if self._is_command(text):
            return ThreadPlacement(channel_id, None, "command")
        if _is_thread(row):
            return await self._existing(message_id, dm=channel_id)
        if await self._answered_in(channel_id, message_id, source_revision):
            return ThreadPlacement(channel_id, None, "answered_in_dm")
        try:
            await self._call(lambda: self._client.create_thread(message_id))
        except FrappeUnavailable as error:
            raise ThreadsUnavailable("Frappe is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except (FrappeRestError, FrappeValueError, ValueError) as error:
            # A duplicate (the student or an earlier poll opened it) or any
            # other refusal: the message itself says whether a thread exists.
            existing = await self._reread(message_id, dm=channel_id)
            if existing is not None:
                return existing
            LOGGER.warning("raven_inbox_thread_open_failed error_type=%s", type(error).__name__)
            return ThreadPlacement(channel_id, None, "open_failed")
        self._creators.put(message_id, True)
        return ThreadPlacement(message_id, channel_id, "opened")

    async def _existing(self, thread_id: str, *, dm: str) -> ThreadPlacement:
        """A message that already roots a thread: the assistant's thread, or the student's own."""

        created_by_assistant = self._creators.get(thread_id)
        if created_by_assistant is None:
            try:
                channel = await self._call(lambda: self._client.get_channel(thread_id))
            except FrappeUnavailable as error:
                raise ThreadsUnavailable("Frappe is unavailable", retry_after_seconds=error.retry_after_seconds) from None
            except (FrappeRestError, FrappeValueError, ValueError) as error:
                LOGGER.warning("raven_inbox_thread_read_failed error_type=%s", type(error).__name__)
                return ThreadPlacement(dm, None, "open_failed")
            created_by_assistant = channel.get("owner") == self._assistant
            self._creators.put(thread_id, created_by_assistant)
        if created_by_assistant:
            return ThreadPlacement(thread_id, dm, "reused")
        return ThreadPlacement(dm, None, "student_thread")

    async def _reread(self, message_id: str, *, dm: str) -> ThreadPlacement | None:
        try:
            message = await self._call(lambda: self._client.get_message(message_id))
        except FrappeUnavailable as error:
            raise ThreadsUnavailable("Frappe is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except (FrappeRestError, FrappeValueError, ValueError):
            return None
        return await self._existing(message_id, dm=dm) if _is_thread(message) else None

    async def _answered_in(self, channel_id: str, message_id: str, source_revision: int) -> bool:
        try:
            return await anyio.to_thread.run_sync(lambda: self._answered.answered_in(
                channel_id=channel_id, message_id=message_id, source_revision=source_revision,
            ))
        except Exception as error:  # noqa: BLE001 - the job store is unavailable: place this question later
            LOGGER.warning("raven_inbox_thread_job_check_failed error_type=%s", type(error).__name__)
            raise ThreadsUnavailable("the answer job store is unavailable") from None

    @staticmethod
    async def _call(call: Callable[[], Any]) -> Any:
        return await anyio.to_thread.run_sync(call)


def _is_thread(row: Mapping[str, Any]) -> bool:
    try:
        return frappe_bool(row.get("is_thread", 0))
    except FrappeValueError:
        return False
