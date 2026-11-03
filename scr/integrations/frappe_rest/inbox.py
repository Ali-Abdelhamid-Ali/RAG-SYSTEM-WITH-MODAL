"""Raven inbox: poll the assistant's messages and hand questions on (WS2).

Raven's webhooks cannot filter direct messages, so the backend reads them.
Every ``RAVEN_POLL_INTERVAL_SECONDS`` the poller lists ``Raven Message`` rows
with the assistant account (Frappe's own permissions limit the answer to the
channels the assistant belongs to), oldest ``modified`` first, from a cursor
kept in our database, and hands each student question to the acceptance use
case through the ``InboxQuestionAcceptor`` port.  After an acceptance it posts
the "⏳" placeholder reply (``RavenReplyPublisher.post_placeholder``).

What it accepts
---------------
* Only ``Text`` messages are questions.  ``Image`` and ``File`` messages pass
  the type filter but are attachments: an image sent with a question shares
  its ``message_batch_id`` and is attached to that question.  A lone image or
  file is skipped (the backend has no image-only or file question).  Every
  other ``message_type`` is skipped.
* Messages owned by the assistant are skipped (the list also excludes them).
* The channel must be a direct message whose members are exactly the student
  and the assistant (``FrappeRestRavenReader.prove_channel``, WS1).

Revisions and idempotency
-------------------------
``source_revision`` is WS1's ``message_source_revision``: an unedited message
is revision 0, an edited one a positive 31-bit number derived from its text,
so a reaction (which also moves ``modified``) is not a new revision and a
real edit is.  The job id is deterministic in (site, channel, message,
revision) and is the primary key of ``rag_chat_jobs``, so the same message at
the same revision is accepted once however often it is read; the in-process
``seen`` set only saves the round trip.

The cursor
----------
``(modified, name)`` of the last row handled, in UTC, never past
``now - RAVEN_POLL_SETTLE_SECONDS`` (Frappe stamps ``modified`` before it
commits, so a slow transaction can surface an older row late; those seconds
are read again and de-duplicated).  It moves only past rows that were handled;
when Frappe or the acceptance is unavailable it stays where it is and the loop
backs off exponentially.  One poller holds the cursor row's lease at a time.

The reconciler
--------------
Every ``RAVEN_RECONCILE_INTERVAL_SECONDS``: re-read the last
``RAVEN_RECONCILE_LOOKBACK_SECONDS`` of messages through the same path (a
question missed for any reason is accepted now), re-post the placeholder of
every open answer job (idempotent by its reply key), and cancel the open job
of a question Raven no longer has (404).  A "⏳" left by an answer that ended
with no notice (edited, deleted or cancelled question) gets the fixed
superseded text.  Delivery and failure notices stay the dispatcher's.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable

import anyio

from scr.integrations.frappe_rest.client import MESSAGE_FIELDS, FrappeRestClient
from scr.integrations.frappe_rest.delivery import (
    RavenReplyError,
    RavenReplyPublisher,
    plain_text_to_raven_html,
)
from scr.integrations.frappe_rest.errors import FrappeNotFound, FrappeRestError, FrappeUnavailable
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.frappe_rest.parsing import (
    FrappeValueError,
    frappe_bool,
    frappe_datetime,
    message_source_revision,
    required_name,
)
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.stores.access import StudentAccessContext

__all__ = [
    "ACCEPTED_MESSAGE_TYPES",
    "INBOX_CONSUMER",
    "InboxAcceptance",
    "InboxCursor",
    "InboxCursorStore",
    "InboxQuestion",
    "InboxQuestionAcceptor",
    "InboxUnavailable",
    "OpenAnswerJob",
    "OpenAnswerJobs",
    "PollReport",
    "RavenInboxPoller",
    "RavenInboxReconciler",
    "RavenInboxService",
    "ReconcileReport",
]

LOGGER = logging.getLogger("rag.raven.inbox")

#: The cursor row's key; one inbox per deployment (one site per base URL).
INBOX_CONSUMER = "raven-inbox-v1"
#: ``message_type`` values that pass the filter; only ``Text`` is a question.
ACCEPTED_MESSAGE_TYPES = frozenset({"Text", "Image", "File"})
_QUESTION_TYPE = "Text"
_IMAGE_TYPE = "Image"
#: Job states after which no placeholder is posted any more.
_TERMINAL_JOB_STATES = frozenset({"delivered", "failed"})
#: A poll drains at most this many full pages before it yields.
_MAX_PAGES_PER_POLL = 20

Outcome = Literal["accepted", "skipped", "retry"]


class InboxUnavailable(RuntimeError):
    """Frappe (or the acceptance) is unavailable; the cursor did not move."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.retry_after_seconds = min(max(int(retry_after_seconds), 1), 3600)


# -- ports (owned here, implemented by the composition root and the DB) ------


@dataclass(frozen=True, slots=True)
class InboxCursor:
    """``(modified, message_id)`` of the last handled row; ``modified`` is aware UTC."""

    modified: datetime
    message_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.modified, datetime) or self.modified.utcoffset() is None:
            raise ValueError("inbox cursor time must be timezone-aware")
        object.__setattr__(self, "modified", self.modified.astimezone(UTC))
        if self.message_id is not None:
            required_name(self.message_id)

    def key(self) -> tuple[datetime, str]:
        return (self.modified, self.message_id or "")


class InboxCursorStore(Protocol):
    """The durable cursor and its lease (``rag_raven_inbox_cursors``)."""

    def claim(
        self, *, consumer: str, site: str, owner: str, lease_seconds: float, initial: InboxCursor
    ) -> InboxCursor | None:
        """Take or renew the lease and return the cursor; ``None`` while another owner holds it."""
        ...

    def advance(self, *, consumer: str, owner: str, cursor: InboxCursor, lease_seconds: float) -> bool:
        """Move the cursor forward (never back) under the lease; ``False`` when the lease is lost."""
        ...

    def release(self, *, consumer: str, owner: str) -> None: ...


@dataclass(frozen=True, slots=True)
class InboxQuestion:
    """One student question in the acceptance contract's terms."""

    owner_user_id: str
    channel_id: str
    message_id: str
    source_revision: int
    question: str
    #: The question's images in send order (2026-11-03: up to ``max_images``).
    image_attachment_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InboxAcceptance:
    """What the acceptance use case decided for one question.

    ``accepted`` carries the deterministic reply key (the job's reply id) and
    the job state; ``skipped`` is final for this revision (denied, conflict,
    invalid); ``retry`` means try again later without moving the cursor.
    """

    outcome: Outcome
    reason: str = ""
    reply_key: str | None = None
    job_state: str | None = None
    retry_after_seconds: int = 1


@runtime_checkable
class InboxQuestionAcceptor(Protocol):
    async def accept(self, question: InboxQuestion) -> InboxAcceptance: ...


@dataclass(frozen=True, slots=True)
class OpenAnswerJob:
    """An accepted answer job that has not reached a terminal state."""

    job_id: str
    owner_user_id: str
    channel_id: str
    question_message_id: str
    source_revision: int
    reply_key: str
    state: str


class OpenAnswerJobs(Protocol):
    """Read and cancel answer jobs (``rag_chat_jobs``) for the reconciler."""

    def list_open(self, *, accepted_before: datetime, limit: int) -> Sequence[OpenAnswerJob]: ...

    def list_silent_failures(self, *, completed_after: datetime, limit: int) -> Sequence[OpenAnswerJob]:
        """Failed answers no notice will follow (edited, deleted, cancelled), with no reply."""
        ...

    def cancel_for_deleted_question(self, *, job_id: str) -> bool: ...


# -- reports -------------------------------------------------------------------


@dataclass(slots=True)
class PollReport:
    leased: bool = True
    read: int = 0
    accepted: int = 0
    skipped: int = 0
    placeholders: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1


@dataclass(slots=True)
class ReconcileReport:
    rescan: PollReport | None = None
    open_jobs: int = 0
    placeholders: int = 0
    cancelled: int = 0
    superseded: int = 0
    unavailable: bool = False


# -- the poller ----------------------------------------------------------------


class _SeenSet:
    """Bounded LRU of handled ``(message_id, revision)`` pairs."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._items: OrderedDict[tuple[str, int], None] = OrderedDict()

    def __contains__(self, key: tuple[str, int]) -> bool:
        if key in self._items:
            self._items.move_to_end(key)
            return True
        return False

    def add(self, key: tuple[str, int]) -> None:
        self._items[key] = None
        self._items.move_to_end(key)
        while len(self._items) > self._capacity:
            self._items.popitem(last=False)


class RavenInboxPoller:
    """Read new student messages once (``poll_once``) or a window again (``rescan``)."""

    def __init__(
        self,
        *,
        client: FrappeRestClient,
        reader: FrappeRestRavenReader,
        acceptor: InboxQuestionAcceptor,
        publisher: RavenReplyPublisher,
        cursor_store: InboxCursorStore,
        settings: RavenInboxSettings,
        site: str,
        owner: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._reader = reader
        self._acceptor = acceptor
        self._publisher = publisher
        self._store = cursor_store
        self._settings = settings
        self._site = required_name(site)
        self._owner = owner or f"inbox-{uuid.uuid4().hex}"
        self._clock = clock
        self._assistant = client.settings.assistant_user
        self._zone = client.settings.zone
        self._seen = _SeenSet(settings.seen_entries)
        self._channels: TtlCache[tuple[str, str], bool] = TtlCache(
            ttl_seconds=client.settings.identity_cache_seconds, max_entries=client.settings.identity_cache_entries
        )
        self._holds_lease = False

    @property
    def holds_lease(self) -> bool:
        return self._holds_lease

    @property
    def publisher(self) -> RavenReplyPublisher:
        return self._publisher

    async def poll_once(self) -> PollReport:
        """Handle every new row up to the settle bound; raise ``InboxUnavailable`` to back off."""

        now = self._clock()
        initial = InboxCursor(now - timedelta(seconds=self._settings.initial_lookback_seconds))
        cursor = await anyio.to_thread.run_sync(
            lambda: self._store.claim(
                consumer=INBOX_CONSUMER, site=self._site, owner=self._owner,
                lease_seconds=self._settings.lease_seconds, initial=initial,
            )
        )
        if cursor is None:
            self._holds_lease = False
            return PollReport(leased=False)
        self._holds_lease = True
        report = PollReport()
        bound = now - timedelta(seconds=self._settings.settle_seconds)
        # An ``InboxUnavailable`` leaves the loop with the cursor at its last
        # durable position; rows handled before it are in ``seen`` and are
        # skipped cheaply when the page is read again.
        for _ in range(_MAX_PAGES_PER_POLL):
            rows = await self._page(after=cursor)
            last_key: tuple[datetime, str] | None = None
            for row, key in rows:
                if key <= cursor.key():
                    continue
                await self._handle(row, report)
                last_key = key
            if last_key is None:
                break
            moved = await self._advance(cursor, last_key, bound)
            if moved is None:
                break
            reached_end = moved.key() == last_key
            cursor = moved
            if len(rows) < self._settings.page_size or not reached_end:
                break
        return report

    async def rescan(self, *, since: datetime) -> PollReport:
        """Re-read every row modified since ``since`` without moving the cursor."""

        report = PollReport()
        position = InboxCursor(since)
        for _ in range(_MAX_PAGES_PER_POLL):
            rows = await self._page(after=position)
            last_key = None
            for row, key in rows:
                if key <= position.key():
                    continue
                await self._handle(row, report)
                last_key = key
            if last_key is None or len(rows) < self._settings.page_size:
                break
            position = InboxCursor(last_key[0], last_key[1] or None)
        return report

    async def release(self) -> None:
        if self._holds_lease:
            self._holds_lease = False
            await anyio.to_thread.run_sync(lambda: self._store.release(consumer=INBOX_CONSUMER, owner=self._owner))

    # -- one page -------------------------------------------------------------

    async def _page(self, *, after: InboxCursor) -> list[tuple[dict[str, Any], tuple[datetime, str]]]:
        """One page after ``after``, sorted by ``(modified, name)``.

        ``modified >= cursor`` keeps a row that shares the cursor's timestamp
        but sorts after its name.  When a full page holds nothing past the
        cursor (every row shares its timestamp), it is asked again with
        ``modified > cursor`` so the loop always progresses.
        """

        rows = await self._list_after(after, operator=">=")
        keyed = self._keyed(rows)
        if len(rows) == self._settings.page_size and all(key <= after.key() for _, key in keyed):
            LOGGER.warning("raven_inbox_page_shares_the_cursor_time page_size=%s", self._settings.page_size)
            rows = await self._list_after(after, operator=">")
            keyed = self._keyed(rows)
        return keyed

    async def _list_after(self, after: InboxCursor, *, operator: str) -> list[dict[str, Any]]:
        since = after.modified.astimezone(self._zone).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")
        try:
            return await self._frappe(
                lambda: self._client.list_messages(
                    filters=(("modified", operator, since), ("owner", "!=", self._assistant)),
                    fields=MESSAGE_FIELDS,
                    order_by="modified asc, name asc",
                    limit=self._settings.page_size,
                )
            )
        except RavenNativeSourceDenied:
            LOGGER.error("raven_inbox_query_rejected")
            raise InboxUnavailable("Frappe rejected the inbox query") from None

    def _keyed(self, rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], tuple[datetime, str]]]:
        keyed: list[tuple[dict[str, Any], tuple[datetime, str]]] = []
        for row in rows:
            try:
                keyed.append((row, (frappe_datetime(row.get("modified"), self._zone), required_name(row.get("name")))))
            except FrappeValueError:
                # A row we cannot even place in order cannot move the cursor.
                LOGGER.warning("raven_inbox_row_unreadable")
        keyed.sort(key=lambda item: item[1])
        return keyed

    async def _advance(
        self, cursor: InboxCursor, last_key: tuple[datetime, str], bound: datetime
    ) -> InboxCursor | None:
        target = InboxCursor(last_key[0], last_key[1]) if last_key[0] <= bound else InboxCursor(bound)
        if target.key() <= cursor.key():
            return cursor
        kept = await anyio.to_thread.run_sync(
            lambda: self._store.advance(
                consumer=INBOX_CONSUMER, owner=self._owner, cursor=target, lease_seconds=self._settings.lease_seconds
            )
        )
        if not kept:
            self._holds_lease = False
            LOGGER.warning("raven_inbox_lease_lost")
            return None
        return target

    # -- one row ----------------------------------------------------------------

    async def _handle(self, row: dict[str, Any], report: PollReport) -> None:
        report.read += 1
        question = await self._question(row, report)
        if question is None:
            return
        seen_key = (question.message_id, question.source_revision)
        if seen_key in self._seen:
            report.skip("seen")
            return
        acceptance = await self._acceptor.accept(question)
        if acceptance.outcome == "retry":
            raise InboxUnavailable("question acceptance is unavailable", retry_after_seconds=acceptance.retry_after_seconds)
        self._seen.add(seen_key)
        if acceptance.outcome == "skipped":
            report.skip(acceptance.reason or "refused")
            return
        report.accepted += 1
        if acceptance.reply_key and acceptance.job_state not in _TERMINAL_JOB_STATES:
            if await self.post_placeholder(
                channel_id=question.channel_id, question_message_id=question.message_id, reply_key=acceptance.reply_key
            ):
                report.placeholders += 1

    async def post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> bool:
        """Post (or find) the "⏳" reply; a failure is logged, the reconciler retries it."""

        try:
            await self._publisher.post_placeholder(
                channel_id=channel_id, question_message_id=question_message_id, reply_key=reply_key
            )
        except RavenReplyError as error:
            LOGGER.warning("raven_inbox_placeholder_failed error_type=%s", type(error).__name__)
            return False
        return True

    async def _question(self, row: dict[str, Any], report: PollReport) -> InboxQuestion | None:
        try:
            name = required_name(row.get("name"))
            owner = required_name(row.get("owner"))
            channel = required_name(row.get("channel_id"))
        except FrappeValueError:
            report.skip("invalid")
            return None
        if owner == self._assistant:
            report.skip("assistant")
            return None
        message_type = row.get("message_type")
        if message_type not in ACCEPTED_MESSAGE_TYPES:
            report.skip("message_type")
            return None
        if message_type != _QUESTION_TYPE:
            # An attachment: an image sent with a question shares its batch
            # and is attached to that question when the question is read.
            report.skip("attachment")
            return None
        content = row.get("content")
        if not isinstance(content, str) or not content.strip():
            report.skip("empty")
            return None
        try:
            revision = message_source_revision(content=content, is_edited=frappe_bool(row.get("is_edited", 0)))
        except FrappeValueError:
            report.skip("invalid")
            return None
        if not await self._is_student_dm(owner=owner, channel=channel):
            report.skip("not_a_student_dm")
            return None
        try:
            image = await self._batch_image(row, owner=owner, channel=channel)
        except RavenNativeSourceDenied:
            report.skip("image_unreadable")
            return None
        if image is False:
            report.skip("too_many_images")
            return None
        return InboxQuestion(
            owner_user_id=owner,
            channel_id=channel,
            message_id=name,
            source_revision=revision,
            question=content,
            image_attachment_ids=image,
        )

    async def _is_student_dm(self, *, owner: str, channel: str) -> bool:
        if self._channels.get((channel, owner)):
            return True
        access = StudentAccessContext(user_id=owner, role="student", course_offering_ids=())
        try:
            await self._frappe(lambda: self._reader.prove_channel(access=access, channel_id=channel))
        except (RavenNativeSourceDenied, FrappeValueError, ValueError):
            return False
        self._channels.put((channel, owner), True)
        return True

    async def _batch_image(self, row: dict[str, Any], *, owner: str, channel: str) -> tuple[str, ...] | Literal[False]:
        """The images sent with the question (its batch), in send order; ``False`` when too many."""

        batch = row.get("message_batch_id")
        if not isinstance(batch, str) or not batch:
            return ()
        limit = self._settings.max_images
        rows = await self._frappe(
            lambda: self._client.list_messages(
                filters=(
                    ("channel_id", "=", channel),
                    ("owner", "=", owner),
                    ("message_batch_id", "=", batch),
                    ("message_type", "=", _IMAGE_TYPE),
                ),
                fields=("name",),
                order_by="creation asc",
                limit=limit + 1,
            )
        )
        if len(rows) > limit:
            return False
        try:
            return tuple(required_name(item.get("name")) for item in rows)
        except FrappeValueError:
            return False

    async def _frappe(self, call: Callable[[], Any]) -> Any:
        """Run a blocking Frappe call; an outage becomes ``InboxUnavailable``.

        A credential or permission refusal (401/403) on the inbox itself is a
        deployment error, not a decision about one message, so it backs off
        too instead of skipping rows.
        """

        try:
            return await anyio.to_thread.run_sync(call)
        except FrappeUnavailable as error:
            raise InboxUnavailable("Frappe is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except RavenNativeSourceUnavailable as error:
            raise InboxUnavailable("Frappe is unavailable", retry_after_seconds=error.retry_after_seconds) from None
        except FrappeNotFound:
            raise RavenNativeSourceDenied("Frappe document is gone") from None
        except FrappeRestError as error:
            if error.status in {401, 403}:
                LOGGER.error("raven_inbox_frappe_refused status=%s", error.status)
                raise InboxUnavailable("Frappe refused the assistant account") from None
            raise RavenNativeSourceDenied("Frappe rejected the request") from None


# -- the reconciler -------------------------------------------------------------


class RavenInboxReconciler:
    """Complete what a poll or a delivery left open (see the module docstring)."""

    def __init__(
        self,
        *,
        poller: RavenInboxPoller,
        jobs: OpenAnswerJobs,
        client: FrappeRestClient,
        settings: RavenInboxSettings,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._poller = poller
        self._jobs = jobs
        self._client = client
        self._settings = settings
        self._clock = clock

    async def reconcile_once(self) -> ReconcileReport:
        report = ReconcileReport()
        now = self._clock()
        try:
            report.rescan = await self._poller.rescan(since=now - timedelta(seconds=self._settings.reconcile_lookback_seconds))
        except InboxUnavailable:
            report.unavailable = True
            return report
        accepted_before = now - timedelta(seconds=self._settings.reconcile_grace_seconds)
        jobs = await anyio.to_thread.run_sync(
            lambda: list(self._jobs.list_open(accepted_before=accepted_before, limit=self._settings.reconcile_batch_size))
        )
        report.open_jobs = len(jobs)
        for job in jobs:
            try:
                await anyio.to_thread.run_sync(lambda job=job: self._client.get_message(job.question_message_id))
            except FrappeNotFound:
                if await anyio.to_thread.run_sync(lambda job=job: self._jobs.cancel_for_deleted_question(job_id=job.job_id)):
                    report.cancelled += 1
                continue
            except FrappeUnavailable:
                report.unavailable = True
                break
            except FrappeRestError as error:
                LOGGER.warning("raven_reconcile_question_unreadable status=%s", error.status)
                continue
            if await self._poller.post_placeholder(
                channel_id=job.channel_id, question_message_id=job.question_message_id, reply_key=job.reply_key
            ):
                report.placeholders += 1
        if not report.unavailable:
            await self._supersede_silent_failures(report, completed_after=now - timedelta(
                seconds=self._settings.reconcile_lookback_seconds))
        return report

    async def _supersede_silent_failures(self, report: ReconcileReport, *, completed_after: datetime) -> None:
        """A "⏳" left by an answer that ended without a notice gets the fixed superseded text."""

        jobs = await anyio.to_thread.run_sync(
            lambda: list(self._jobs.list_silent_failures(completed_after=completed_after,
                                                         limit=self._settings.reconcile_batch_size))
        )
        placeholder = self._client.settings.placeholder_text.strip()
        superseded_html = plain_text_to_raven_html(self._settings.superseded_text)
        publisher = self._poller.publisher
        for job in jobs:
            try:
                reply = await publisher.find_reply(
                    channel_id=job.channel_id, question_message_id=job.question_message_id, reply_key=job.reply_key
                )
                if reply is None:
                    continue
                current = await anyio.to_thread.run_sync(lambda reply=reply: self._client.get_message(reply.message_id))
                if not isinstance(current.get("content"), str) or current["content"].strip() != placeholder:
                    continue
                await publisher.publish_final(reply=reply, text_html=superseded_html)
                report.superseded += 1
            except (RavenReplyError, FrappeRestError) as error:
                LOGGER.warning("raven_reconcile_supersede_failed error_type=%s", type(error).__name__)


# -- the loop ------------------------------------------------------------------


class RavenInboxService:
    """Poll forever with backoff, and reconcile on its own interval, while leased."""

    def __init__(
        self,
        *,
        poller: RavenInboxPoller,
        reconciler: RavenInboxReconciler,
        settings: RavenInboxSettings,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._poller = poller
        self._reconciler = reconciler
        self._settings = settings
        self._monotonic = monotonic
        self._failures = 0
        self._next_reconcile = 0.0

    def next_delay(self, *, failed: bool, retry_after_seconds: int = 1) -> float:
        """The pause before the next poll: the interval, or an exponential backoff."""

        if not failed:
            self._failures = 0
            return self._settings.poll_interval_seconds
        self._failures += 1
        backoff = self._settings.poll_interval_seconds * (2 ** min(self._failures, 16))
        return min(self._settings.backoff_max_seconds, max(backoff, float(retry_after_seconds)))

    async def run_once(self) -> float:
        """One poll (and a reconcile when due); returns the delay before the next one."""

        try:
            report = await self._poller.poll_once()
        except InboxUnavailable as error:
            LOGGER.warning("raven_inbox_unavailable retry_after=%s", error.retry_after_seconds)
            return self.next_delay(failed=True, retry_after_seconds=error.retry_after_seconds)
        except Exception as error:  # noqa: BLE001 - one bad poll must not stop the inbox
            LOGGER.error("raven_inbox_poll_failed error_type=%s", type(error).__name__)
            return self.next_delay(failed=True)
        if report.leased and self._monotonic() >= self._next_reconcile:
            self._next_reconcile = self._monotonic() + self._settings.reconcile_interval_seconds
            try:
                outcome = await self._reconciler.reconcile_once()
                LOGGER.info(
                    "raven_inbox_reconciled open=%s placeholders=%s cancelled=%s unavailable=%s",
                    outcome.open_jobs, outcome.placeholders, outcome.cancelled, outcome.unavailable,
                )
            except Exception as error:  # noqa: BLE001 - the next interval retries
                LOGGER.error("raven_inbox_reconcile_failed error_type=%s", type(error).__name__)
        return self.next_delay(failed=False)

    async def run(self, stop: anyio.Event) -> None:
        try:
            while not stop.is_set():
                delay = await self.run_once()
                with anyio.move_on_after(delay):
                    await stop.wait()
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self._poller.release()
                except Exception as error:  # noqa: BLE001 - the lease expires on its own
                    LOGGER.warning("raven_inbox_release_failed error_type=%s", type(error).__name__)
