"""Raven inbox: poll the assistant's messages and hand questions on (WS2).

Raven's webhooks cannot filter direct messages, so the backend reads them.
Raven limits ``get_list`` of ``Raven Message`` to the caller's own rows
(``raven/permissions.py``), so the assistant reads its students' messages
through Raven's member API (2026-11-03): every ``RAVEN_POLL_INTERVAL_SECONDS``
the poller lists its DM channels (``get_all_channels``), and for each channel
whose ``last_message_timestamp`` is past the cursor it reads the channel's
latest ``page_size`` messages (``get_messages``).  The student rows newer than
the cursor are handled oldest ``modified`` first and each question goes to the
acceptance use case through the ``InboxQuestionAcceptor`` port.  After an
acceptance it posts the "⏳" placeholder reply
(``RavenReplyPublisher.post_placeholder``).  An edit does not move
``last_message_timestamp``, so an edited question in a quiet channel waits for
the channel's next message.

What it accepts
---------------
* Only ``Text`` messages are questions.  ``Image`` and ``File`` messages pass
  the type filter but are attachments: an image (or a DICOM ``File``) sent
  with a question shares its ``message_batch_id`` and is attached to it.  A lone image or
  file is skipped (the backend has no image-only or file question).  Every
  other ``message_type`` is skipped.
* Messages owned by the assistant are skipped (the list also excludes them).
* The channel must be a direct message whose members are exactly the student
  and the assistant (``FrappeRestRavenReader.prove_channel``, WS1), or a
  thread the student opened on a message of that DM (W6, 2026-11-05).
* A ``File`` that is a PDF, DOCX, PPTX or TXT (W6) goes into the student's
  private library in the conversation's chosen course through the
  ``InboxFileIntake`` port (see "Student files" below).

Threads (W6, 2026-11-05)
------------------------
A Raven thread is a conversation of its own.  Besides its DMs the poller lists
the assistant's human threads (``get_all_threads``); a thread of a DM is read
like a DM and proven by ``prove_channel`` (``is_dm_thread``, the root message
in the student's proven DM, members exactly the two).  Its questions carry the
parent DM (``InboxQuestion.parent_channel_id``) so the composition root seeds
the thread with the DM's chosen course on its first acceptance; answers go
into the thread.

A thread per question (2026-11-09, owner)
-----------------------------------------
With ``RAVEN_INBOX_REPLY_IN_NEW_THREAD`` on, a new question in the DM is
answered in a thread the assistant opens on it (``reply_threads.ReplyThreads``,
Raven's own ``create_thread``): the question's channel becomes the thread and
its parent the DM, so it starts with no history and the DM's chosen material.
Commands stay in the DM; a refusal found before acceptance (images, files) is
answered in the DM.  The root re-read after the thread exists maps to the same
thread, so the job id (and the answer) stays one.

Student files (W6, 2026-11-05)
------------------------------
Every reply about one file is a reply to the file message with the reply key
``file-<message id>``, posted and edited through the same idempotent publisher
as answers: "📄" when the file is taken, then "✅" or "❌".  The library stages
it under ``raven-<message id>``; before downloading anything the poller looks
for that reply, and a pending reply is only re-checked (``InboxFileIntake.state``),
never downloaded again unless the library has no file under the key.  A
pending file is checked at most every ``file_status_poll_seconds`` and not at
all once older than ``file_max_age_seconds``.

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

Log lines (plan 2026-11-10, phase 1)
------------------------------------
Every row a poll reads ends in one ``raven_inbox_message`` metric: its
opaque ``message_id``, ``duration_ms`` and ``outcome`` -- ``success`` (with the
``job_id`` when a job was accepted), ``cancelled`` (ignored or refused, with
its ``refusal_reason`` code, e.g. ``attachment``, ``seen``, ``rate_limited``)
or ``failure`` (with ``error_class`` and, when known, a ``refusal_reason``).
A failed poll, reconcile or cold-start step is a ``stage_failure`` metric
(``route_label`` names the step, ``error_class`` the exception).  No message
text, channel name or student email ever reaches a log line.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from hashlib import sha256
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, Protocol, runtime_checkable

import anyio
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.delivery import (
    PublishedReply,
    RavenReplyError,
    RavenReplyPublisher,
    RavenReplyUnavailable,
    plain_text_to_raven_html,
)
from scr.integrations.frappe_rest.errors import (
    FrappeNotFound,
    FrappeProtocolError,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.frappe_rest.parsing import (
    STUDENT_FILE_SUFFIXES,
    FrappeValueError,
    file_message_filename,
    frappe_bool,
    frappe_datetime,
    is_question_image_message,
    is_student_file_message,
    message_source_revision,
    required_name,
)
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.reply_threads import ReplyThreads, ThreadsUnavailable
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.observability import log_metric
from scr.stores.access import StudentAccessContext

__all__ = [
    "ACCEPTED_MESSAGE_TYPES",
    "ColdStartReport",
    "FILE_NOTICES",
    "FileCourse",
    "FileStaging",
    "FileState",
    "INBOX_CONSUMER",
    "InboxFileIntake",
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
    "SKIP_NOTICES",
    "file_idempotency_key",
    "file_reply_key",
]

LOGGER = logging.getLogger("rag.raven.inbox")

#: The cursor row's key; one inbox per deployment (one site per base URL).
INBOX_CONSUMER = "raven-inbox-v1"
#: ``message_type`` values that pass the filter; only ``Text`` is a question.
ACCEPTED_MESSAGE_TYPES = frozenset({"Text", "Image", "File"})
_QUESTION_TYPE = "Text"
#: Job states after which no placeholder is posted any more.
_TERMINAL_JOB_STATES = frozenset({"delivered", "failed"})
#: A poll drains at most this many full pages before it yields.
_MAX_PAGES_PER_POLL = 20
#: The fixed reply a student gets when a message is refused (2026-11-03): a
#: refusal without a word looks like a dead assistant.  Keyed by skip reason
#: (or ``refused_<status>`` for an acceptance refusal); other skips get none.
SKIP_NOTICES: dict[str, str] = {
    "too_many_images": "يمكن إرسال 4 صور بحد أقصى مع السؤال. أعد إرسال السؤال بعدد أقل من الصور.",
    "image_unreadable": "تعذّرت قراءة الصورة المرفقة. أرسلها مرة أخرى بصيغة PNG أو JPEG.",
    # B9: more student files in one question than ``RAVEN_INBOX_MAX_BATCH_FILES``.
    "too_many_files": "يمكن إرفاق 3 ملفات بحد أقصى مع السؤال. أعد إرسال السؤال بعدد أقل من الملفات.",
    "refused_403": "لا أستطيع الإجابة على هذا الحساب الآن. تأكد أنك مسجَّل في مقرر منشور ثم أعد المحاولة.",
    "refused_422": "لم أتمكن من قراءة هذا السؤال. أعد صياغته وأرسله مرة أخرى.",
    # R5 (2026-11-05): the shared question limit; the acceptor sends the text
    # with its configured numbers (``InboxAcceptance.notice``), this is the default's.
    "refused_429": "وصلت لحد الأسئلة: 10 أسئلة كل 5 دقايق. استنى شوية وابعت تاني.",
}

#: Acceptance refusals with a notice of their own (``SKIP_NOTICES`` key).
_REFUSAL_NOTICES: dict[str, str] = {"native_image_unsupported": "image_unreadable"}

#: W6 (2026-11-05): the fixed replies about a student's file.  ``received``
#: is the pending text; ``refused`` takes one of ``FILE_REFUSAL_REASONS``.
FILE_NOTICES: dict[str, str] = {
    "received": "📄 استلمت الملف وبجهّزه…",
    "ready": "✅ جاهز، اسأل عنه",
    "refused": "❌ اترفض ({reason})",
    "no_course": "📄 اختر المادة أولًا بالأمر /مواد، ثم أرسل الملف مرة أخرى.",
    "many_courses": "📄 اخترت أكثر من مادة. اختر مادة واحدة بالأمر /مواد، ثم أرسل الملف مرة أخرى.",
    "unsupported_file": "📄 أستطيع حفظ ملفات PDF وDOCX وPPTX وTXT فقط.",
}
#: Why a file was refused, in the student's words (keyed by ``FileStaging.reason`` / ``FileState.reason``).
FILE_REFUSAL_REASONS: dict[str, str] = {
    "too_large": "الملف أكبر من الحد المسموح 50 ميجابايت",
    "unsupported": "نوع الملف أو محتواه غير مدعوم",
    "not_enrolled": "لست مسجَّلًا في هذه المادة",
    "no_text": "لم أجد في الملف نصًا قابلًا للقراءة",
    "file_gone": "تعذّر تنزيل الملف من المحادثة",
    "failed": "تعذّرت معالجة الملف",
}

Outcome = Literal["accepted", "skipped", "retry"]


class InboxUnavailable(RuntimeError):
    """Frappe (or the acceptance) is unavailable; the cursor did not move.

    ``reason`` is a code label for the log (``frappe_unavailable``, the
    acceptance's own reason, ...), never free text.
    """

    def __init__(self, message: str, *, retry_after_seconds: int = 1, reason: str = "unavailable") -> None:
        super().__init__(message)
        self.retry_after_seconds = min(max(int(retry_after_seconds), 1), 3600)
        self.reason = reason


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


class ChannelScan(BaseModel):
    """Durable continuation of one bounded, newest-first channel scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    channel_id: str = Field(min_length=1, max_length=255)
    mode: Literal["poll", "rescan"]
    lower_modified: AwareDatetime
    lower_message_id: str | None = Field(default=None, max_length=255)
    upper_bound: AwareDatetime
    before_message_id: str | None = Field(default=None, max_length=255)
    complete: bool = False

    def lower(self) -> InboxCursor:
        return InboxCursor(self.lower_modified, self.lower_message_id)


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

    def load_channel_scan(self, *, consumer: str, site: str) -> ChannelScan | None: ...
    def pending_channel_scans(self, *, site: str, mode: str) -> Sequence[ChannelScan]: ...
    def save_channel_scan(self, *, consumer: str, site: str, scan: ChannelScan | None, owner: str | None) -> None: ...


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
    #: W6: the DM a thread question's thread hangs off; ``None`` in the DM itself.
    parent_channel_id: str | None = None
    #: B9 (release 2026-11-08): the student files sent in the question's own
    #: batch, in send order (at most ``max_batch_files``); the answer waits
    #: for them (``file_idempotency_key`` of each is the library key).
    file_message_ids: tuple[str, ...] = ()

    @property
    def pending_file_keys(self) -> tuple[str, ...]:
        return tuple(file_idempotency_key(message_id) for message_id in self.file_message_ids)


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
    #: The HTTP status of a ``skipped`` refusal (403 not allowed, 422 invalid,
    #: 429 over the question limit), if any.
    status: int | None = None
    #: The fixed reply's text when the acceptor words it (R5: the limit's own
    #: numbers); ``None`` uses ``SKIP_NOTICES["refused_<status>"]``.
    notice: str | None = None
    #: The accepted job's id (an opaque UUID), for the message's log line.
    job_id: str | None = None


@runtime_checkable
class InboxQuestionAcceptor(Protocol):
    async def accept(self, question: InboxQuestion) -> InboxAcceptance: ...


@dataclass(frozen=True, slots=True)
class FileCourse:
    """The one course a student's file goes to (W6).

    ``chosen`` carries the library ``course_ref``; ``none``/``many`` ask the
    student to pick one course; ``denied`` refuses (not a student of it);
    ``retry`` means the library could not be read now.
    """

    outcome: Literal["chosen", "none", "many", "denied", "retry"]
    course_ref: str | None = None


@dataclass(frozen=True, slots=True)
class FileStaging:
    """What the library did with one file: ``reason`` is a ``FILE_REFUSAL_REASONS`` key when refused."""

    outcome: Literal["accepted", "refused", "retry"]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class FileState:
    """A staged file's state; ``missing`` means the library holds nothing under the key."""

    status: Literal["missing", "processing", "ready", "failed", "retry"]
    reason: str = ""


@runtime_checkable
class InboxFileIntake(Protocol):
    """The student's private library, as the inbox needs it (W6, 2026-11-05)."""

    async def course(self, *, owner_user_id: str, channel_id: str, parent_channel_id: str | None) -> FileCourse: ...

    async def stage(
        self, *, owner_user_id: str, course_ref: str, filename: str, content: bytes, idempotency_key: str,
    ) -> FileStaging: ...

    async def state(self, *, owner_user_id: str, idempotency_key: str) -> FileState: ...


def file_reply_key(message_id: str) -> str:
    """The reply key of every reply about one file message."""

    return f"file-{message_id}"


_KEY_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")


def file_idempotency_key(message_id: str) -> str:
    """The library idempotency key of one file message: ``raven-<message id>``.

    The library takes 16..128 characters of ``[A-Za-z0-9-._~]``; a message id
    that does not fit is hashed, so the key stays deterministic.
    """

    key = f"raven-{message_id}"
    if 16 <= len(key) <= 128 and set(key) <= _KEY_CHARACTERS:
        return key
    return "raven-" + sha256(message_id.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class _PendingFile:
    """A file whose "📄" reply waits for the library (in process; a rescan rebuilds it)."""

    message_id: str
    owner: str
    channel_id: str
    parent_channel_id: str | None
    file_url: str
    created_at: datetime
    reply: PublishedReply
    staged: bool = False
    next_check: datetime | None = None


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
    #: B3: ``model_cold_start`` while the answer waits for a sleeping model.
    failure_kind: str | None = None


class OpenAnswerJobs(Protocol):
    """Read and cancel answer jobs (``rag_chat_jobs``) for the reconciler."""

    def list_open(self, *, accepted_before: datetime, limit: int) -> Sequence[OpenAnswerJob]: ...

    def list_silent_failures(self, *, completed_after: datetime, limit: int) -> Sequence[OpenAnswerJob]:
        """Failed answers no notice will follow (edited, deleted, cancelled), with no reply."""
        ...

    def cancel_for_deleted_question(self, *, job_id: str) -> bool: ...

    def list_waiting_for_model(self, *, limit: int) -> Sequence[OpenAnswerJob]:
        """Answers waiting for a cold model now (B3): requeued, not generating yet."""
        ...

    def is_waiting_for_model(self, *, job_id: str) -> bool:
        """Whether one answer still waits for the cold model (re-read just before an edit)."""
        ...


# -- reports -------------------------------------------------------------------


@dataclass(slots=True)
class PollReport:
    leased: bool = True
    read: int = 0
    accepted: int = 0
    skipped: int = 0
    placeholders: int = 0
    #: Fixed replies posted to refused messages (``SKIP_NOTICES``).
    notices: int = 0
    #: W6: files taken into the library, and file replies that reached "✅"/"❌".
    files_staged: int = 0
    files_finished: int = 0
    #: 2026-11-09: threads the assistant opened for new DM questions.
    threads_opened: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def merge(self, other: "PollReport") -> None:
        """Add one row's counts (``_handle`` counts each row on its own report)."""

        self.read += other.read
        self.accepted += other.accepted
        self.skipped += other.skipped
        self.placeholders += other.placeholders
        self.notices += other.notices
        self.files_staged += other.files_staged
        self.files_finished += other.files_finished
        self.threads_opened += other.threads_opened
        for reason, count in other.reasons.items():
            self.reasons[reason] = self.reasons.get(reason, 0) + count


@dataclass(slots=True)
class _RowResult:
    """What one row ended in, for its ``raven_inbox_message`` line."""

    job_id: str | None = None
    http_status: int | None = None


@dataclass(slots=True)
class ReconcileReport:
    rescan: PollReport | None = None
    open_jobs: int = 0
    placeholders: int = 0
    cancelled: int = 0
    superseded: int = 0
    unavailable: bool = False


@dataclass(slots=True)
class ColdStartReport:
    """One look for answers waiting for a cold model (B3)."""

    waiting: int = 0
    #: "⏳" replies edited to the cold-start text in this pass.
    notices: int = 0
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
        file_intake: InboxFileIntake | None = None,
        reply_threads: ReplyThreads | None = None,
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
        #: ``(channel, owner)`` -> the proven parent DM of a thread, ``""`` for a DM.
        self._channels: TtlCache[tuple[str, str], str] = TtlCache(
            ttl_seconds=client.settings.identity_cache_seconds, max_entries=client.settings.identity_cache_entries
        )
        self._holds_lease = False
        self._scan_mode: Literal["poll", "rescan"] = "poll"
        #: The channel windows read by the current poll (a batch's images are in them).
        self._channel_rows: dict[str, list[dict[str, Any]]] = {}
        self._file_intake = file_intake if settings.file_intake_enabled else None
        #: W6: files waiting for the library, by message id; and files whose reply is final.
        self._pending_files: OrderedDict[str, _PendingFile] = OrderedDict()
        self._finished_files = _SeenSet(settings.seen_entries)
        #: 2026-11-09: where a new DM question is answered (``reply_threads``).
        self._threads = reply_threads if settings.reply_in_new_thread else None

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
        self._lease_cursor = cursor
        report = PollReport()
        self._scan_mode = "poll"
        bound = now - timedelta(seconds=self._settings.settle_seconds)
        # An ``InboxUnavailable`` leaves the loop with the cursor at its last
        # durable position; rows handled before it are in ``seen`` and are
        # skipped cheaply when the page is read again.
        for _ in range(_MAX_PAGES_PER_POLL):
            rows = await self._page(after=cursor)
            last_key = await self._handle_rows(rows, after=self._page_after, report=report)
            await self._commit_channel_scans()
            if self._scan_incomplete:
                break  # keep the global lower bound until every channel is read
            if last_key is None:
                if self._pending_scans and self._scan_ceiling > cursor.modified:
                    await self._advance(cursor, (self._scan_ceiling, ""), bound)
                break
            moved = await self._advance(cursor, last_key, min(bound, self._scan_ceiling))
            if moved is None:
                break
            reached_end = moved.key() == last_key
            cursor = moved
            self._lease_cursor = cursor
            if len(rows) < self._settings.page_size or not reached_end:
                break
        await self.check_pending_files(report)
        return report

    async def rescan(self, *, since: datetime) -> PollReport:
        """Re-read every row modified since ``since`` without moving the cursor."""

        report = PollReport()
        self._scan_mode = "rescan"
        position = InboxCursor(since)
        for _ in range(_MAX_PAGES_PER_POLL):
            rows = await self._page(after=position)
            last_key = await self._handle_rows(rows, after=self._page_after, report=report)
            await self._commit_channel_scans()
            if self._scan_incomplete or last_key is None or len(rows) < self._settings.page_size:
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
        if len(rows) == self._settings.page_size and all(key <= self._page_after for _, key in keyed):
            LOGGER.warning("raven_inbox_page_shares_the_cursor_time page_size=%s", self._settings.page_size)
            rows = await self._list_after(after, operator=">")
            keyed = self._keyed(rows)
        return keyed

    async def _list_after(self, after: InboxCursor, *, operator: str) -> list[dict[str, Any]]:
        """Student rows modified after ``after`` in the DMs that moved since then (see the module docstring)."""

        self._page_after = after.key()
        self._pending_scans: dict[str, ChannelScan] = {}
        self._scan_incomplete = False
        self._scan_ceiling = self._clock()
        newer = (lambda value: value > after.modified) if operator == ">" else (lambda value: value >= after.modified)
        try:
            channels = list(await self._frappe(self._client.list_direct_message_channels))
            channels.extend(await self._dm_threads(newer))
            rows: list[dict[str, Any]] = []
            self._channel_rows = {}
            moved: list[str] = []
            for channel in channels:
                channel_id = channel.get("name")
                if not isinstance(channel_id, str) or not channel_id or frappe_bool(channel.get("is_self_message", 0)):
                    continue
                if not self._moved_since(channel, newer):
                    continue
                moved.append(channel_id)
            pending_scans = await anyio.to_thread.run_sync(
                lambda: self._store.pending_channel_scans(site=self._site, mode=self._scan_mode)
            )
            moved.extend(scan.channel_id for scan in pending_scans)
            # Capacity plan 2026-11-09: the moved channels are read at most
            # ``concurrency`` at once (300 new questions were 300 reads in a row).
            read: dict[str, list[dict[str, Any]]] = {}

            async def read_channel(channel_id: str) -> None:
                read[channel_id] = await self._channel_since(channel_id, after)

            await self._bounded([partial(read_channel, channel_id) for channel_id in dict.fromkeys(moved)])
            for channel_id in dict.fromkeys(moved):
                messages = read[channel_id]
                self._channel_rows[channel_id] = messages
                for message in messages:
                    if message.get("owner") == self._assistant:
                        continue
                    try:
                        modified = frappe_datetime(message.get("modified"), self._zone)
                    except FrappeValueError:
                        continue
                    scan = self._pending_scans[channel_id]
                    if (modified, str(message.get("name") or "")) > scan.lower().key():
                        rows.append({**message, "channel_id": message.get("channel_id") or channel_id})
            return rows
        except RavenNativeSourceDenied:
            LOGGER.error("raven_inbox_query_rejected")
            raise InboxUnavailable("Frappe rejected the inbox query", reason="query_rejected") from None

    def _scan_consumer(self, channel_id: str) -> str:
        digest = sha256(channel_id.encode("utf-8")).hexdigest()[:48]
        return f"scan:{self._scan_mode}:{digest}"

    async def _renew_scan_lease(self) -> None:
        if not self._holds_lease:
            return
        kept = await anyio.to_thread.run_sync(partial(
            self._store.advance, consumer=INBOX_CONSUMER, owner=self._owner, cursor=self._lease_cursor,
            lease_seconds=self._settings.lease_seconds,
        ))
        if not kept:
            self._holds_lease = False
            raise InboxUnavailable("the inbox scan lease was lost")

    async def _commit_channel_scans(self) -> None:
        # Never checkpoint pages before acceptance succeeds. If the global
        # lease is lost the DB adapter refuses the checkpoint as well.
        for channel_id, scan in self._pending_scans.items():
            await self._renew_scan_lease()
            await anyio.to_thread.run_sync(partial(
                self._store.save_channel_scan, consumer=self._scan_consumer(channel_id), site=self._site,
                scan=scan if self._scan_incomplete else None,
                owner=self._owner if self._holds_lease else None,
            ))

    async def _channel_since(self, channel_id: str, after: InboxCursor) -> list[dict[str, Any]]:
        """Read bounded pages, retaining an oldest-message continuation across restarts.

        Partial channels pin the global cursor. Completed channels remain marked
        while another is partial. All continuations are cleared only after every
        returned row has been handled and every channel reached its lower bound.
        Rescans retain their original lower bound even as the lookback window moves.
        """
        scan = await anyio.to_thread.run_sync(partial(
            self._store.load_channel_scan, consumer=self._scan_consumer(channel_id), site=self._site,
        ))
        if scan is None or (scan.complete and scan.lower().key() != after.key()):
            scan = ChannelScan(channel_id=channel_id, mode=self._scan_mode,
                               lower_modified=after.modified, lower_message_id=after.message_id,
                               upper_bound=self._clock())
        self._scan_ceiling = min(self._scan_ceiling, scan.upper_bound)
        self._page_after = min(self._page_after, scan.lower().key())
        if scan.complete:
            self._pending_scans[channel_id] = scan
            return []
        limit = self._settings.page_size
        before = scan.before_message_id
        messages = []
        complete = False
        for _ in range(self._settings.channel_scan_max_pages):
            await self._renew_scan_lease()
            if before is None:
                page = await self._frappe(lambda: self._client.channel_messages(channel_id, limit=limit))
            else:
                page = await self._frappe(partial(
                    self._client.older_channel_messages, channel_id, from_message=before, limit=limit,
                ))
            messages.extend(page)
            if not page:
                complete = True
                break
            oldest = page[-1]
            try:
                next_before = required_name(oldest.get("name"))
                creation = frappe_datetime(oldest.get("creation"), self._zone)
            except FrappeValueError:
                raise InboxUnavailable("a channel continuation is invalid") from None
            if next_before == before:
                raise InboxUnavailable("a channel continuation did not advance")
            before = next_before
            if len(page) < limit or creation <= scan.lower_modified:
                complete = True
                break
        self._scan_incomplete |= not complete
        self._pending_scans[channel_id] = scan.model_copy(update={"before_message_id": before, "complete": complete})
        return messages

    async def _dm_threads(self, newer: Callable[[datetime], bool]) -> list[dict[str, Any]]:
        """The assistant's threads of a DM that moved since the cursor (W6), latest activity first.

        ``get_all_threads`` pages by offset in ``last_message_timestamp``
        order, so paging stops at the first page that ends at a thread that
        has not moved.  Each one is proven before any of its messages is used.
        """

        limit = self._settings.page_size
        threads: list[dict[str, Any]] = []
        for page_number in range(_MAX_PAGES_PER_POLL):
            page = await self._frappe(
                lambda start=page_number * limit: self._client.list_dm_threads(limit=limit, start_after=start)
            )
            for row in page:
                try:
                    is_dm_thread = frappe_bool(row.get("is_dm_thread", 0))
                except FrappeValueError:
                    continue
                if is_dm_thread and isinstance(row.get("name"), str) and row["name"]:
                    threads.append({"name": row["name"], "last_message_timestamp": row.get("last_message_timestamp")})
            if len(page) < limit or not self._moved_since(page[-1], newer):
                break
        return threads

    def _moved_since(self, channel: dict[str, Any], newer: Callable[[datetime], bool]) -> bool:
        """Whether a DM had a message since the cursor; an unreadable timestamp is read to be safe."""

        last = channel.get("last_message_timestamp")
        if not last:
            return False
        try:
            return newer(frappe_datetime(last, self._zone))
        except FrappeValueError:
            return True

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
        target = InboxCursor(last_key[0], last_key[1] or None) if last_key[0] <= bound else InboxCursor(bound)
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

    # -- the rows of one page -------------------------------------------------------

    async def _handle_rows(
        self, rows: list[tuple[dict[str, Any], tuple[datetime, str]]], *, after: tuple[datetime, str], report: PollReport,
    ) -> tuple[datetime, str] | None:
        """Handle the rows past ``after``; return the last key, or ``None`` when there was none.

        Capacity plan 2026-11-09: up to ``RAVEN_INBOX_CONCURRENCY`` students
        at once (acceptance and the "⏳" are Frappe and database round trips;
        300 questions one after another took minutes).  One student's rows
        stay strictly in their order, so a question still follows the files
        and images of its own batch and its rate limit counts in order.  The
        cursor moves only after every row is handled; an ``InboxUnavailable``
        stops the poll with the cursor where it was (the rows already handled
        are in ``seen`` and accepting again is idempotent).
        """

        pending = [(row, key) for row, key in rows if key > after]
        if not pending:
            return None
        by_student: dict[str, list[dict[str, Any]]] = {}
        for row, _key in pending:
            by_student.setdefault(str(row.get("owner") or ""), []).append(row)

        async def handle_student(student_rows: list[dict[str, Any]]) -> None:
            for row in student_rows:
                await self._handle(row, report)

        await self._bounded([partial(handle_student, student_rows) for student_rows in by_student.values()])
        return pending[-1][1]

    async def _bounded(self, jobs: list[Callable[[], Awaitable[None]]]) -> None:
        """Run ``jobs`` at most ``concurrency`` at once; the first error is raised as itself."""

        if not jobs:
            return
        limiter = anyio.CapacityLimiter(self._settings.concurrency)

        async def run(job: Callable[[], Awaitable[None]]) -> None:
            async with limiter:
                await job()

        try:
            async with anyio.create_task_group() as group:
                for job in jobs:
                    group.start_soon(run, job)
        except BaseExceptionGroup as errors:
            raise _first_error(errors) from None

    # -- one row ----------------------------------------------------------------

    async def _handle(self, row: dict[str, Any], report: PollReport) -> None:
        """Handle one row on a report of its own, then write its one ``raven_inbox_message`` line."""

        await self._renew_scan_lease()
        started = time.monotonic()
        row_report = PollReport()
        result = _RowResult()
        try:
            await self._handle_row(row, row_report, result)
        except BaseException as error:
            report.merge(row_report)
            _log_message(row, row_report, result, started=started, error=error)
            raise
        report.merge(row_report)
        _log_message(row, row_report, result, started=started, error=None)

    async def _handle_row(self, row: dict[str, Any], report: PollReport, result: _RowResult) -> None:
        report.read += 1
        question = await self._question(row, report)
        if question is None:
            return
        seen_key = (question.message_id, question.source_revision)
        if seen_key in self._seen:
            report.skip("seen")
            return
        acceptance = await self._acceptor.accept(question)
        result.http_status = acceptance.status
        if acceptance.outcome == "retry":
            raise InboxUnavailable(
                "question acceptance is unavailable", retry_after_seconds=acceptance.retry_after_seconds,
                reason=acceptance.reason or "acceptance_unavailable",
            )
        self._seen.add(seen_key)
        if acceptance.outcome == "skipped":
            report.skip(acceptance.reason or "refused")
            if acceptance.status is not None:
                # A refusal named for its own notice (an image the model does
                # not read, 2026-11-16) says that; any other says its status's.
                await self._skip_notice(
                    f"refused_{acceptance.status}", channel_id=question.channel_id,
                    message_id=question.message_id, revision=question.source_revision, report=report,
                    text=acceptance.notice or SKIP_NOTICES.get(_REFUSAL_NOTICES.get(acceptance.reason or "", "")),
                )
            return
        report.accepted += 1
        result.job_id = acceptance.job_id
        if acceptance.reply_key and acceptance.job_state not in _TERMINAL_JOB_STATES:
            if await self.post_placeholder(
                channel_id=question.channel_id, question_message_id=question.message_id, reply_key=acceptance.reply_key
            ):
                report.placeholders += 1

    async def _skip_notice(
        self, reason: str, *, channel_id: str, message_id: str, revision: int, report: PollReport,
        text: str | None = None,
    ) -> None:
        """Reply to a refused message with its fixed notice (idempotent by a reply key of its own)."""

        text = SKIP_NOTICES.get(reason) if text is None else text
        if text is None:
            return
        try:
            reply = await self._publisher.post_placeholder(
                channel_id=channel_id, question_message_id=message_id,
                reply_key=f"notice-{message_id}-{revision}",
            )
            await self._publisher.publish_final(reply=reply, text_html=plain_text_to_raven_html(text))
        except RavenReplyError as error:
            _log_stage_failure("delivery", "inbox_skip_notice", error)
            return
        report.notices += 1

    async def post_placeholder(self, *, channel_id: str, question_message_id: str, reply_key: str) -> bool:
        """Post (or find) the "⏳" reply; a failure is logged, the reconciler retries it."""

        try:
            await self._publisher.post_placeholder(
                channel_id=channel_id, question_message_id=question_message_id, reply_key=reply_key
            )
        except RavenReplyError as error:
            _log_stage_failure("delivery", "inbox_placeholder", error)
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
        image_only = False
        if message_type != _QUESTION_TYPE:
            if self._file_intake is not None and is_student_file_message(row):
                await self._file(row, name=name, owner=owner, channel=channel, report=report)
                return None
            # An attachment: an image sent with a question shares its batch
            # and is attached to that question when the question is read.
            # B1 (2026-11-10): an image whose batch holds no text is itself
            # the question -- the images, and no words (the model card).
            if not await self._image_only_question(row, name=name, owner=owner, channel=channel):
                report.skip("attachment")
                return None
            image_only = True
        content = "" if image_only else row.get("content")
        if not image_only and (not isinstance(content, str) or not content.strip()):
            report.skip("empty")
            return None
        try:
            revision = message_source_revision(content=content, is_edited=frappe_bool(row.get("is_edited", 0)))
        except FrappeValueError:
            report.skip("invalid")
            return None
        parent = await self._proven_parent(owner=owner, channel=channel)
        if parent is None:
            report.skip("not_a_student_dm")
            return None
        try:
            image = await self._batch_image(row, owner=owner, channel=channel)
        except RavenNativeSourceDenied:
            image = None
        if image_only and image == ():
            # A single image sent outside a batch.
            image = (name,)
        files = await self._batch_files(row, owner=owner, channel=channel) if isinstance(image, tuple) else ()
        if image is None or image is False or files is False:
            reason = "image_unreadable" if image is None else "too_many_images" if image is False else "too_many_files"
            report.skip(reason)
            if (name, revision) not in self._seen:
                self._seen.add((name, revision))
                await self._skip_notice(reason, channel_id=channel, message_id=name, revision=revision, report=report)
            return None
        answer_channel, answer_parent = channel, parent or None
        if self._threads is not None:
            try:
                placement = await self._threads.place(
                    row=row, channel_id=channel, parent_channel_id=answer_parent, message_id=name,
                    source_revision=revision, text=content,
                )
            except ThreadsUnavailable as error:
                raise InboxUnavailable(
                    "the question's thread is unavailable", retry_after_seconds=error.retry_after_seconds,
                    reason="thread_unavailable",
                ) from None
            answer_channel, answer_parent = placement.channel_id, placement.parent_channel_id
            if placement.placement == "opened":
                report.threads_opened += 1
        return InboxQuestion(
            owner_user_id=owner,
            channel_id=answer_channel,
            message_id=name,
            source_revision=revision,
            question=content,
            image_attachment_ids=image,
            parent_channel_id=answer_parent,
            file_message_ids=files,
        )

    async def _proven_parent(self, *, owner: str, channel: str) -> str | None:
        """``""`` for the student's DM, the parent DM for a thread of it, ``None`` when neither."""

        cached = self._channels.get((channel, owner))
        if cached is not None:
            return cached
        access = StudentAccessContext(user_id=owner, role="student", course_offering_ids=())
        try:
            proven = await self._frappe(lambda: self._reader.prove_channel(access=access, channel_id=channel))
        except (RavenNativeSourceDenied, FrappeValueError, ValueError):
            return None
        parent = proven.parent_channel_id or ""
        self._channels.put((channel, owner), parent)
        return parent

    # -- student files (W6) ------------------------------------------------------

    async def _file(self, row: dict[str, Any], *, name: str, owner: str, channel: str, report: PollReport) -> None:
        """Take one file message into the student's library, or find where it stands (module docstring)."""

        if (name, 0) in self._finished_files or name in self._pending_files:
            report.skip("file_seen")
            return
        parent = await self._proven_parent(owner=owner, channel=channel)
        if parent is None:
            report.skip("not_a_student_dm")
            return
        try:
            created = frappe_datetime(row.get("creation"), self._zone)
            file_url = required_name(row.get("file"))
        except FrappeValueError:
            report.skip("invalid")
            return
        if self._clock() - created > timedelta(seconds=self._settings.file_max_age_seconds):
            report.skip("file_too_old")
            return
        pending = _PendingFile(
            message_id=name, owner=owner, channel_id=channel, parent_channel_id=parent or None,
            file_url=file_url, created_at=created, reply=PublishedReply(message_id=name, channel_id=channel),
        )
        try:
            existing = await self._publisher.find_reply(
                channel_id=channel, question_message_id=name, reply_key=file_reply_key(name)
            )
        except RavenReplyError as error:
            LOGGER.warning("raven_inbox_file_reply_unreadable error_type=%s", type(error).__name__)
            report.skip("file_retry")
            return
        if existing is not None:
            # Taken before (this process or another): never download it again
            # while the library holds it; only a pending reply is followed.
            report.skip("file_seen")
            try:
                current = await self._frappe(lambda: self._client.get_message(existing.message_id))
            except RavenNativeSourceDenied:
                current = {}  # the reply is gone: nothing more is said about this file
            if self._is_pending_file_text(current.get("content")):
                pending.reply = existing
                self._track(pending)
            else:
                self._finished_files.add((name, 0))
            return
        try:
            filename = file_message_filename(file_url)
        except FrappeValueError:
            filename = ""
        if not filename.lower().endswith(STUDENT_FILE_SUFFIXES):
            await self._file_reply(pending, FILE_NOTICES["unsupported_file"], report=report, first=True)
            report.skip("unsupported_file")
            return
        course = await self._file_intake.course(  # type: ignore[union-attr]
            owner_user_id=owner, channel_id=channel, parent_channel_id=pending.parent_channel_id
        )
        if course.outcome == "retry" or (course.outcome == "chosen" and not course.course_ref):
            report.skip("file_retry")
            return
        if course.outcome != "chosen":
            await self._file_reply(pending, self._course_notice(course), report=report, first=True)
            report.skip(f"file_{course.outcome}")
            return
        if not await self._file_reply(pending, FILE_NOTICES["received"], report=report, first=True, final=False):
            report.skip("file_retry")
            return
        self._track(pending)
        await self._stage(pending, course.course_ref, report)  # type: ignore[arg-type]

    async def check_pending_files(self, report: PollReport) -> None:
        """Follow every pending "📄" reply whose next check is due (throttled per file)."""

        if self._file_intake is None:
            return
        now = self._clock()
        for pending in list(self._pending_files.values()):
            if now - pending.created_at > timedelta(seconds=self._settings.file_max_age_seconds):
                self._pending_files.pop(pending.message_id, None)
                LOGGER.warning("raven_inbox_file_status_expired")
                continue
            if pending.next_check is not None and now < pending.next_check:
                continue
            pending.next_check = now + timedelta(seconds=self._settings.file_status_poll_seconds)
            try:
                await self._follow_file(pending, report)
            except InboxUnavailable:
                raise
            except Exception as error:  # noqa: BLE001 - one file must not stop the inbox; the next check retries
                LOGGER.warning("raven_inbox_file_status_failed error_type=%s", type(error).__name__)

    async def _follow_file(self, pending: _PendingFile, report: PollReport) -> None:
        """One due check of a pending file: finish it, or stage it when the library has nothing yet."""

        state = await self._file_intake.state(  # type: ignore[union-attr]
            owner_user_id=pending.owner, idempotency_key=file_idempotency_key(pending.message_id)
        )
        if state.status == "ready":
            await self._finish_file(pending, FILE_NOTICES["ready"], report)
        elif state.status == "failed":
            await self._finish_file(pending, self._refused(state.reason or "failed"), report)
        elif state.status == "missing" and not pending.staged:
            course = await self._file_intake.course(  # type: ignore[union-attr]
                owner_user_id=pending.owner, channel_id=pending.channel_id,
                parent_channel_id=pending.parent_channel_id,
            )
            if course.outcome == "chosen" and course.course_ref:
                await self._stage(pending, course.course_ref, report)
            elif course.outcome in {"none", "many", "denied"}:
                await self._finish_file(pending, self._course_notice(course), report)

    async def _stage(self, pending: _PendingFile, course_ref: str, report: PollReport) -> None:
        """Download the file once and hand it to the library under its deterministic key."""

        try:
            filename = file_message_filename(pending.file_url)
            content = await anyio.to_thread.run_sync(
                lambda: self._client.download_file(pending.file_url, limit=self._settings.file_max_bytes)
            )
        except FrappeProtocolError:
            await self._finish_file(pending, self._refused("too_large"), report)
            return
        except (FrappeNotFound, FrappeValueError):
            await self._finish_file(pending, self._refused("file_gone"), report)
            return
        except FrappeRestError as error:
            LOGGER.warning("raven_inbox_file_download_failed status=%s", error.status)
            return
        staging = await self._file_intake.stage(  # type: ignore[union-attr]
            owner_user_id=pending.owner, course_ref=course_ref, filename=filename, content=content,
            idempotency_key=file_idempotency_key(pending.message_id),
        )
        if staging.outcome == "accepted":
            pending.staged = True
            report.files_staged += 1
        elif staging.outcome == "refused":
            await self._finish_file(pending, self._refused(staging.reason or "failed"), report)

    async def _finish_file(self, pending: _PendingFile, text: str, report: PollReport) -> None:
        if await self._file_reply(pending, text, report=report, first=False):
            self._pending_files.pop(pending.message_id, None)
            self._finished_files.add((pending.message_id, 0))
            report.files_finished += 1

    async def _file_reply(
        self, pending: _PendingFile, text: str, *, report: PollReport, first: bool, final: bool = True
    ) -> bool:
        """Post (``first``) or edit the one reply about a file; a final text ends it."""

        try:
            if first:
                pending.reply = await self._publisher.post_placeholder(
                    channel_id=pending.channel_id, question_message_id=pending.message_id,
                    reply_key=file_reply_key(pending.message_id),
                )
            await self._publisher.publish_final(reply=pending.reply, text_html=plain_text_to_raven_html(text))
        except RavenReplyError as error:
            LOGGER.warning("raven_inbox_file_reply_failed error_type=%s", type(error).__name__)
            return False
        if first and final:
            self._finished_files.add((pending.message_id, 0))
            report.notices += 1
        return True

    def _track(self, pending: _PendingFile) -> None:
        self._pending_files[pending.message_id] = pending
        while len(self._pending_files) > self._settings.seen_entries:
            self._pending_files.popitem(last=False)

    def _is_pending_file_text(self, content: Any) -> bool:
        """Whether a file reply still waits: the "📄" text, or the "⏳" a crash left before it."""

        if not isinstance(content, str):
            return False
        text = content.strip()
        return text in {FILE_NOTICES["received"], self._client.settings.placeholder_text.strip()}

    @staticmethod
    def _refused(reason: str) -> str:
        return FILE_NOTICES["refused"].format(reason=FILE_REFUSAL_REASONS.get(reason, FILE_REFUSAL_REASONS["failed"]))

    def _course_notice(self, course: FileCourse) -> str:
        if course.outcome == "many":
            return FILE_NOTICES["many_courses"]
        if course.outcome == "denied":
            return self._refused("not_enrolled")
        return FILE_NOTICES["no_course"]

    async def _image_only_question(self, row: dict[str, Any], *, name: str, owner: str, channel: str) -> bool:
        """B1: whether this image row is a question of its own -- no text in its batch, and the batch's first image.

        Read from the message types and batch ids only.  A batch with text is
        that text's question (the image rides with it), and a batch of several
        images is one question, asked once, by its first image.
        """

        if not self._settings.image_only_questions or not is_question_image_message(row):
            return False
        texts = await self._batch_members(
            row, owner=owner, channel=channel, member=lambda item: item.get("message_type") == _QUESTION_TYPE,
            limit=self._settings.page_size,
        )
        if texts is False or texts:
            return False
        images = await self._batch_members(
            row, owner=owner, channel=channel, member=is_question_image_message, limit=self._settings.page_size,
        )
        return images is not False and (not images or images[0] == name)

    async def _batch_image(self, row: dict[str, Any], *, owner: str, channel: str) -> tuple[str, ...] | Literal[False]:
        """The images sent with the question (its batch), in send order; ``False`` when too many."""

        return await self._batch_members(
            row, owner=owner, channel=channel, member=is_question_image_message, limit=self._settings.max_images,
        )

    async def _batch_files(self, row: dict[str, Any], *, owner: str, channel: str) -> tuple[str, ...] | Literal[False]:
        """B9: the student files sent with the question (its batch), in send order; ``False`` when too many.

        Only with file intake on: each such file is staged by ``_file`` (its
        row is read before the question's, Raven writes a batch's files
        first), and the answer waits for it.  A file of an unsupported type is
        refused on its own reply and never waited for.
        """

        if self._file_intake is None:
            return ()

        def waitable(item: dict[str, Any]) -> bool:
            if not is_student_file_message(item):
                return False
            try:
                return file_message_filename(item["file"]).lower().endswith(STUDENT_FILE_SUFFIXES)
            except FrappeValueError:
                return False

        return await self._batch_members(
            row, owner=owner, channel=channel, member=waitable, limit=self._settings.max_batch_files,
        )

    async def _batch_members(
        self, row: dict[str, Any], *, owner: str, channel: str, member: Callable[[dict[str, Any]], bool], limit: int,
    ) -> tuple[str, ...] | Literal[False]:
        """The messages of the question's batch that ``member`` takes, in send order; ``False`` over ``limit``."""

        batch = row.get("message_batch_id")
        if not isinstance(batch, str) or not batch:
            return ()
        # Raven writes a batch's files before its text in one transaction, so
        # the channel window read for this poll holds them; a rescan or a
        # message read outside a poll reads the window around the question.
        channel_rows = self._channel_rows.get(channel)
        if channel_rows is None or not any(item.get("name") == row.get("name") for item in channel_rows):
            channel_rows = await self._frappe(
                lambda: self._client.channel_messages(
                    channel, limit=self._settings.page_size, base_message=required_name(row.get("name"))
                )
            )
        members = sorted(
            (
                item for item in channel_rows
                if item.get("owner") == owner and item.get("message_batch_id") == batch and member(item)
            ),
            key=lambda item: (str(item.get("creation")), str(item.get("name"))),
        )
        if len(members) > limit:
            return False
        try:
            return tuple(required_name(item.get("name")) for item in members)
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
            raise InboxUnavailable(
                "Frappe is unavailable", retry_after_seconds=error.retry_after_seconds, reason="frappe_unavailable"
            ) from None
        except RavenNativeSourceUnavailable as error:
            raise InboxUnavailable(
                "Frappe is unavailable", retry_after_seconds=error.retry_after_seconds, reason="frappe_unavailable"
            ) from None
        except FrappeNotFound:
            raise RavenNativeSourceDenied("Frappe document is gone") from None
        except FrappeRestError as error:
            if error.status in {401, 403}:
                _log_stage_failure("admission", "inbox_frappe_call", error, http_status=error.status,
                                   refusal_reason="frappe_refused")
                raise InboxUnavailable("Frappe refused the assistant account", reason="frappe_refused") from None
            raise RavenNativeSourceDenied("Frappe rejected the request") from None


def _first_error(errors: BaseExceptionGroup) -> BaseException:
    """The error a sequential loop would have raised: an outage first, else the first one."""

    leaves: list[BaseException] = []

    def collect(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for inner in error.exceptions:
                collect(inner)
        else:
            leaves.append(error)

    collect(errors)
    for leaf in leaves:
        if isinstance(leaf, InboxUnavailable):
            return leaf
    return next((leaf for leaf in leaves if not isinstance(leaf, anyio.get_cancelled_exc_class())), leaves[0])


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
        #: Jobs whose "⏳" already says the model is waking (in process; the
        #: content check keeps the edit idempotent across restarts too).
        self._announced: set[str] = set()

    async def announce_model_waits(self) -> ColdStartReport:
        """Edit the "⏳" of every answer waiting for a cold model to the cold-start text (B3).

        Only a reply that still reads exactly the placeholder is edited, and
        only while the job still waits (re-read just before the edit), so a
        final answer or a failure notice is never overwritten; the dispatcher
        later replaces the cold-start text with the answer the usual way.
        """

        report = ColdStartReport()
        try:
            jobs = await anyio.to_thread.run_sync(
                lambda: list(self._jobs.list_waiting_for_model(limit=self._settings.reconcile_batch_size))
            )
        except Exception as error:  # noqa: BLE001 - the job store is unavailable: the next check retries
            _log_stage_failure("readiness", "cold_start_jobs_read", error)
            report.unavailable = True
            return report
        report.waiting = len(jobs)
        self._announced &= {job.job_id for job in jobs}
        placeholder = self._client.settings.placeholder_text.strip()
        notice_html = plain_text_to_raven_html(self._settings.cold_start_text)
        publisher = self._poller.publisher
        for job in jobs:
            if job.job_id in self._announced:
                continue
            try:
                reply = await publisher.find_reply(
                    channel_id=job.channel_id, question_message_id=job.question_message_id, reply_key=job.reply_key
                )
                if reply is None:
                    continue  # the poller has not posted the "⏳" yet: the next check edits it
                current = await anyio.to_thread.run_sync(lambda reply=reply: self._client.get_message(reply.message_id))
                content = current.get("content")
                if not isinstance(content, str) or content.strip() != placeholder:
                    self._announced.add(job.job_id)  # already the notice, or past the "⏳"
                    continue
                if not await anyio.to_thread.run_sync(lambda job=job: self._jobs.is_waiting_for_model(job_id=job.job_id)):
                    continue
                if not await publisher.publish_notice(reply=reply, reply_key=job.reply_key, text_html=notice_html):
                    continue
            except (RavenReplyError, FrappeRestError) as error:
                _log_stage_failure("readiness", "cold_start_notice", error, job_id=job.job_id)
                if isinstance(error, (RavenReplyUnavailable, FrappeUnavailable)):
                    report.unavailable = True
                    break
                continue
            self._announced.add(job.job_id)
            report.notices += 1
        return report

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
            except FrappeUnavailable as error:
                _log_stage_failure("admission", "reconcile_question_read", error, job_id=job.job_id,
                                   http_status=error.status)
                report.unavailable = True
                break
            except FrappeRestError as error:
                _log_stage_failure("admission", "reconcile_question_read", error, job_id=job.job_id,
                                   http_status=error.status)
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
        waiting_texts = {self._client.settings.placeholder_text.strip(), self._settings.cold_start_text.strip()}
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
                # B3: a "⏳" the cold-start check edited is still a placeholder.
                if not isinstance(current.get("content"), str) or current["content"].strip() not in waiting_texts:
                    continue
                await publisher.publish_final(reply=reply, text_html=superseded_html)
                report.superseded += 1
            except (RavenReplyError, FrappeRestError) as error:
                _log_stage_failure("admission", "reconcile_supersede", error, job_id=job.job_id)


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
        self._next_cold_start_check = 0.0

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
            _log_stage_failure("admission", "inbox_poll", error, refusal_reason=error.reason)
            return self.next_delay(failed=True, retry_after_seconds=error.retry_after_seconds)
        except Exception as error:  # noqa: BLE001 - one bad poll must not stop the inbox
            _log_stage_failure("admission", "inbox_poll", error)
            return self.next_delay(failed=True)
        _log_poll(report)
        if report.leased and self._monotonic() >= self._next_reconcile:
            self._next_reconcile = self._monotonic() + self._settings.reconcile_interval_seconds
            try:
                _log_reconcile(await self._reconciler.reconcile_once())
            except Exception as error:  # noqa: BLE001 - the next interval retries
                _log_stage_failure("admission", "inbox_reconcile", error)
        check_every = self._settings.cold_start_check_seconds
        if report.leased and check_every > 0 and self._monotonic() >= self._next_cold_start_check:
            self._next_cold_start_check = self._monotonic() + check_every
            try:
                _log_cold_start(await self._reconciler.announce_model_waits())
            except Exception as error:  # noqa: BLE001 - the next check retries
                _log_stage_failure("readiness", "inbox_cold_start", error)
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


# -- metrics (W5-c, 2026-11-05) -------------------------------------------------
#
# The production JSON formatter (``scr/observability.py``) drops any plain
# ``LOGGER.info`` text; a summary reaches the logs only as a ``log_metric``
# event with allowlisted integer and boolean fields (``inbox_*``).


def _log_poll(report: PollReport) -> None:
    """One ``raven_inbox_poll`` event for a poll that did something (an idle poll stays silent)."""

    if not (report.read or report.notices or report.files_finished):
        return
    log_metric(
        "raven_inbox_poll", inbox_leased=report.leased, inbox_read=report.read, inbox_accepted=report.accepted,
        inbox_skipped=report.skipped, inbox_placeholders=report.placeholders, inbox_notices=report.notices,
        inbox_files_staged=report.files_staged, inbox_files_finished=report.files_finished,
        inbox_threads_opened=report.threads_opened,
    )


def _log_reconcile(report: ReconcileReport) -> None:
    log_metric(
        "raven_inbox_reconcile", inbox_open_jobs=report.open_jobs, inbox_placeholders=report.placeholders,
        inbox_cancelled=report.cancelled, inbox_superseded=report.superseded, inbox_unavailable=report.unavailable,
        inbox_read=report.rescan.read if report.rescan is not None else 0,
        inbox_accepted=report.rescan.accepted if report.rescan is not None else 0,
    )


def _log_cold_start(report: ColdStartReport) -> None:
    """One ``raven_inbox_cold_start`` event when answers wait for a cold model."""

    if not (report.waiting or report.unavailable):
        return
    log_metric(
        "raven_inbox_cold_start", inbox_waiting_jobs=report.waiting, inbox_cold_start_notices=report.notices,
        inbox_unavailable=report.unavailable,
    )


# -- per-message and failure lines (plan 2026-11-10, phase 1) ----------------------


def _log_message(
    row: dict[str, Any], row_report: PollReport, result: _RowResult, *, started: float, error: BaseException | None,
) -> None:
    """The one ``raven_inbox_message`` line of a row: ids, codes and a duration only."""

    fields: dict[str, Any] = {"duration_ms": max(int((time.monotonic() - started) * 1000), 0)}
    message_id = row.get("name")
    if isinstance(message_id, str):
        fields["message_id"] = message_id
    if result.http_status is not None:
        fields["http_status"] = result.http_status
    reason = next(reversed(row_report.reasons), None) if row_report.reasons else None
    if error is not None:
        cancelled = isinstance(error, anyio.get_cancelled_exc_class())
        fields["outcome"] = "cancelled" if cancelled else "failure"
        fields["error_class"] = type(error).__name__
        if isinstance(error, InboxUnavailable):
            fields["refusal_reason"] = error.reason
    elif reason is not None:
        fields["outcome"] = "cancelled"
        fields["refusal_reason"] = reason
    else:
        fields["outcome"] = "success"
        if result.job_id is not None:
            fields["job_id"] = result.job_id
    log_metric("raven_inbox_message", **fields)


def _log_stage_failure(stage: str, route_label: str, error: BaseException, **fields: Any) -> None:
    """A failed inbox step as a ``stage_failure`` metric (never the exception's text)."""

    fields = {key: value for key, value in fields.items() if value is not None}
    log_metric("stage_failure", stage=stage, route_label=route_label, outcome="failure",
               error_class=type(error).__name__, **fields)
