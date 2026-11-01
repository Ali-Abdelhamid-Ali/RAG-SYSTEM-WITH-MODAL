"""The LMS change poller: the REST replacement of the bridge's change notice (review-fix-a).

The deleted bridge posted one ``LmsSyncNotice`` per changed ``LMS Course``,
``Course Chapter``, ``Course Lesson`` or lesson ``File`` from a bench
``doc_events`` hook to ``POST /v1/admin/lms-sync/notify``.  That route is
mounted only with ``LEGACY_BRIDGE_ROUTES_ENABLED`` and no code may run in the
university's bench, so in ``RAVEN_INTEGRATION_MODE=rest`` the backend asks
instead: every ``RAVEN_LMS_CHANGE_POLL_INTERVAL_SECONDS`` it lists, with the
read-only service account, the rows of those four doctypes whose ``modified``
passed their cursor, and hands one notice per row to the same requester the
notify route used (``LmsSyncJobRequester.request``), which merges them into
one debounced ``lms_sync`` job.  The sync re-reads everything it needs; a
notice is only a hint, exactly as before.

* **Cursor and lease.**  One row per doctype in ``rag_raven_inbox_cursors``
  (the inbox's generic cursor table, consumer ``lms-changes-v1:<kind>``), so
  no migration is needed and only one poller advances each cursor at a time.
  ``(modified, name)`` in UTC, never past ``now - settle_seconds``; it moves
  only after every notice of the poll was recorded (at least once).
* **Bounded.**  ``page_size`` rows per request, at most ``_MAX_PAGES_PER_POLL``
  pages per doctype per poll; more than ``max_notices`` changes (or a name a
  notice cannot carry) ask for one full sync instead of many targeted ones.
* **What it cannot see.**  A deletion or a reorder (the LMS rewrites a child
  row's ``idx`` without touching ``modified``) moves no cursor; the periodic
  full sync (``RAVEN_LMS_SYNC_INTERVAL_SECONDS``) still covers both.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.inbox import InboxCursor, InboxCursorStore
from scr.integrations.frappe_rest.parsing import FrappeValueError, frappe_datetime, required_name
from scr.integrations.frappe_rest.settings import LmsChangePollSettings
from scr.integrations.lms_contract import LmsSyncNotice

__all__ = [
    "LMS_CHANGE_SOURCES",
    "LmsChangePoller",
    "LmsChangePollRunner",
    "LmsChangeReport",
    "LmsChangeSink",
    "LmsChangeSource",
]

LOGGER = logging.getLogger("rag.raven.lms_changes")

_MAX_PAGES_PER_POLL = 20


@dataclass(frozen=True, slots=True)
class LmsChangeSource:
    """One polled doctype: its cursor row and its fixed extra filters."""

    doctype: str
    consumer: str
    filters: tuple[tuple[str, str, str], ...] = ()


#: The four doctypes the bridge's ``doc_events`` hook watched.
LMS_CHANGE_SOURCES: tuple[LmsChangeSource, ...] = (
    LmsChangeSource("LMS Course", "lms-changes-v1:course"),
    LmsChangeSource("Course Chapter", "lms-changes-v1:chapter"),
    LmsChangeSource("Course Lesson", "lms-changes-v1:lesson"),
    LmsChangeSource("File", "lms-changes-v1:file", (("attached_to_doctype", "=", "Course Lesson"),)),
)


@runtime_checkable
class LmsChangeSink(Protocol):
    """``LmsSyncJobRequester``: record that a sync is wanted (``None`` = everything)."""

    def request(self, notice: LmsSyncNotice | None) -> None: ...


@dataclass(slots=True)
class LmsChangeReport:
    leased: int = 0
    changes: int = 0
    notices: int = 0
    full_sync: bool = False
    advanced: list[str] = field(default_factory=list)


class LmsChangePoller:
    """``poll_once``: read every doctype's new rows, request their syncs, then advance."""

    def __init__(
        self,
        *,
        client: FrappeRestClient,
        cursor_store: InboxCursorStore,
        sink: LmsChangeSink,
        settings: LmsChangePollSettings,
        site: str,
        sources: Sequence[LmsChangeSource] = LMS_CHANGE_SOURCES,
        owner: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._store = cursor_store
        self._sink = sink
        self._settings = settings
        self._site = required_name(site)
        self._sources = tuple(sources)
        self._owner = owner or f"lms-changes-{uuid.uuid4().hex}"
        self._clock = clock
        self._zone = client.settings.zone

    def poll_once(self) -> LmsChangeReport:
        now = self._clock()
        bound = InboxCursor(now - timedelta(seconds=self._settings.settle_seconds))
        initial = InboxCursor(now - timedelta(seconds=self._settings.initial_lookback_seconds))
        report = LmsChangeReport()
        notices: list[LmsSyncNotice] = []
        moves: list[tuple[LmsChangeSource, InboxCursor]] = []
        for source in self._sources:
            cursor = self._store.claim(
                consumer=source.consumer, site=self._site, owner=self._owner,
                lease_seconds=self._settings.lease_seconds, initial=initial,
            )
            if cursor is None:
                continue
            report.leased += 1
            last: InboxCursor | None = None
            for row_name, modified in self._changes(source, after=cursor, bound=bound):
                report.changes += 1
                last = InboxCursor(modified, row_name)
                try:
                    notices.append(LmsSyncNotice(doctype=source.doctype, name=row_name, event="update", modified=modified))
                except ValidationError:
                    # A name the notice cannot carry: the full sync reads it anyway.
                    report.full_sync = True
            if last is not None:
                moves.append((source, last))
        if report.full_sync or len(notices) > self._settings.max_notices:
            report.full_sync = True
            self._sink.request(None)
        else:
            for notice in notices:
                self._sink.request(notice)
            report.notices = len(notices)
        for source, cursor in moves:
            if self._store.advance(
                consumer=source.consumer, owner=self._owner, cursor=cursor, lease_seconds=self._settings.lease_seconds,
            ):
                report.advanced.append(source.doctype)
        return report

    def release(self) -> None:
        for source in self._sources:
            self._store.release(consumer=source.consumer, owner=self._owner)

    def _changes(
        self, source: LmsChangeSource, *, after: InboxCursor, bound: InboxCursor
    ) -> list[tuple[str, datetime]]:
        """``(name, modified)`` of every row after ``after`` and not past ``bound``, in order."""

        found: list[tuple[str, datetime]] = []
        position = after
        for _ in range(_MAX_PAGES_PER_POLL):
            rows = self._page(source, position, bound, operator=">=")
            keyed = [key for key in rows if key > position.key()]
            if len(rows) == self._settings.page_size and not keyed:
                # A full page that shares the cursor's timestamp: step past it.
                rows = self._page(source, position, bound, operator=">")
                keyed = [key for key in rows if key > position.key()]
            found.extend((name, modified) for modified, name in keyed)
            if not keyed or len(rows) < self._settings.page_size:
                break
            position = InboxCursor(keyed[-1][0], keyed[-1][1])
        return found

    def _page(
        self, source: LmsChangeSource, after: InboxCursor, bound: InboxCursor, *, operator: str
    ) -> list[tuple[datetime, str]]:
        since = self._site_time(after.modified)
        until = self._site_time(bound.modified)
        rows = self._client.list_documents(
            source.doctype,
            principal="service",
            filters=(("modified", operator, since), ("modified", "<=", until), *source.filters),
            fields=("name", "modified"),
            order_by="modified asc, name asc",
            limit=self._settings.page_size,
        )
        keyed: list[tuple[datetime, str]] = []
        for row in rows:
            try:
                keyed.append((frappe_datetime(row.get("modified"), self._zone), required_name(row.get("name"))))
            except FrappeValueError:
                LOGGER.warning("lms_change_row_unreadable doctype=%s", source.doctype)
        keyed.sort()
        return keyed

    def _site_time(self, value: datetime) -> str:
        return value.astimezone(self._zone).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


class LmsChangePollRunner:
    """A daemon thread that runs ``poll_once`` on the interval, backing off on failure."""

    def __init__(self, poller: LmsChangePoller, *, settings: LmsChangePollSettings,
                 sleep_event: threading.Event | None = None) -> None:
        self._poller = poller
        self._settings = settings
        self._stop = sleep_event or threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self.run, name="lms-change-poller", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float | None = None) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        try:
            self._poller.release()
        except Exception as error:  # noqa: BLE001 - shutdown is best effort
            LOGGER.warning("lms_change_release_failed error_type=%s", type(error).__name__)

    def run(self) -> None:
        delay = 0.0
        while not self._stop.wait(delay):
            delay = self.run_once(previous_delay=delay)

    def run_once(self, *, previous_delay: float = 0.0) -> float:
        """One poll; returns the delay before the next one (backoff after a failure)."""

        started = time.monotonic()
        try:
            report = self._poller.poll_once()
        except Exception as error:  # noqa: BLE001 - the loop must survive any outage
            LOGGER.warning("lms_change_poll_failed error_type=%s", type(error).__name__)
            base = max(previous_delay, self._settings.interval_seconds)
            return min(base * 2, self._settings.backoff_max_seconds)
        if report.changes:
            LOGGER.info(
                "lms_change_poll changes=%d notices=%d full_sync=%s", report.changes, report.notices, report.full_sync,
            )
        return max(self._settings.interval_seconds - (time.monotonic() - started), 0.0)
