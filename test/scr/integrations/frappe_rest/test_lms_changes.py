"""The REST LMS change poller that replaces the bridge's notice (review-fix-a)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scr.integrations.frappe_rest.lms_changes import (
    LMS_CHANGE_SOURCES,
    LmsChangePoller,
    LmsChangePollRunner,
    LmsChangeSink,
)
from scr.integrations.frappe_rest.settings import FrappeRestSettingsError, LmsChangePollSettings
from scr.stores.library.lms_sync import LmsSyncJobRequester, notice_targets
from test.scr.integrations.frappe_rest._fake_frappe import SERVICE_KEY, FakeFrappe
from test.scr.integrations.frappe_rest.test_inbox import MemoryCursorStore

NOW = datetime(2026, 10, 29, 9, 10, tzinfo=UTC)
SITE = "frappe.example.invalid"


class _Sink:
    def __init__(self, *, fail: bool = False) -> None:
        self.notices: list[object] = []
        self.fail = fail

    def request(self, notice) -> None:
        if self.fail:
            raise RuntimeError("database down")
        self.notices.append(notice)


def _poller(fake: FakeFrappe, store: MemoryCursorStore, sink: _Sink, **settings) -> LmsChangePoller:
    return LmsChangePoller(
        client=fake.client(), cursor_store=store, sink=sink, settings=LmsChangePollSettings(**settings),
        site=SITE, owner="poller-a", clock=lambda: NOW,
    )


def _stamp(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def _world() -> FakeFrappe:
    fake = FakeFrappe()
    fake.put("Course Lesson", {"name": "les-1", "modified": _stamp(10)})
    fake.put("Course Chapter", {"name": "ch-1", "modified": _stamp(5)})
    fake.put("File", {"name": "file-1", "modified": _stamp(3), "attached_to_doctype": "Course Lesson"})
    fake.put("File", {"name": "chat-upload", "modified": _stamp(3), "attached_to_doctype": "Raven Message"})
    fake.put("LMS Course", {"name": "old", "modified": _stamp(24 * 60)})
    return fake


def test_the_requester_is_the_sink_the_notify_route_used() -> None:
    assert isinstance(LmsSyncJobRequester(lambda: None), LmsChangeSink)
    assert [source.doctype for source in LMS_CHANGE_SOURCES] == ["LMS Course", "Course Chapter", "Course Lesson", "File"]


def test_a_poll_asks_one_targeted_sync_per_change_with_the_service_account() -> None:
    fake, store, sink = _world(), MemoryCursorStore(now=NOW), _Sink()
    report = _poller(fake, store, sink).poll_once()
    names = sorted((notice.doctype, notice.name) for notice in sink.notices)
    assert names == [("Course Chapter", "ch-1"), ("Course Lesson", "les-1"), ("File", "file-1")]
    assert report.leased == 4 and report.notices == 3 and not report.full_sync
    assert all(notice_targets(notice) is not None for notice in sink.notices)
    assert all(r.headers["authorization"] == SERVICE_KEY.authorization() for r in fake.requests)
    # The cursor moved: a second poll finds nothing new.
    sink.notices.clear()
    assert _poller(fake, store, sink).poll_once().changes == 0 and sink.notices == []


def test_a_change_inside_the_settle_window_waits_for_the_next_poll() -> None:
    fake, store, sink = FakeFrappe(), MemoryCursorStore(now=NOW), _Sink()
    fake.put("Course Lesson", {"name": "fresh", "modified": _stamp(0.01)})
    assert _poller(fake, store, sink, settle_seconds=60).poll_once().changes == 0


def test_too_many_changes_ask_for_one_full_sync() -> None:
    fake, store, sink = FakeFrappe(), MemoryCursorStore(now=NOW), _Sink()
    for index in range(6):
        fake.put("Course Lesson", {"name": f"les-{index}", "modified": _stamp(10 - index)})
    report = _poller(fake, store, sink, max_notices=5, page_size=2).poll_once()
    assert report.full_sync and report.changes == 6 and sink.notices == [None]


def test_a_failed_request_does_not_move_the_cursor() -> None:
    fake, store = _world(), MemoryCursorStore(now=NOW)
    with pytest.raises(RuntimeError):
        _poller(fake, store, _Sink(fail=True)).poll_once()
    sink = _Sink()
    assert _poller(fake, store, sink).poll_once().notices == 3


def test_another_poller_holding_the_lease_reads_nothing() -> None:
    fake, store = _world(), MemoryCursorStore(now=NOW)
    _poller(fake, store, _Sink()).poll_once()
    other = LmsChangePoller(client=fake.client(), cursor_store=store, sink=_Sink(), settings=LmsChangePollSettings(),
                            site=SITE, owner="poller-b", clock=lambda: NOW)
    assert other.poll_once().leased == 0


def test_the_runner_backs_off_after_a_failure_and_recovers() -> None:
    settings = LmsChangePollSettings(interval_seconds=10, lease_seconds=30, backoff_max_seconds=35)

    class _Flaky:
        calls = 0

        def poll_once(self):
            self.calls += 1
            if self.calls <= 3:
                raise RuntimeError("frappe down")
            from scr.integrations.frappe_rest.lms_changes import LmsChangeReport

            return LmsChangeReport()

        def release(self) -> None:
            return None

    runner = LmsChangePollRunner(_Flaky(), settings=settings)  # type: ignore[arg-type]
    delays = [runner.run_once(previous_delay=0.0)]
    delays.append(runner.run_once(previous_delay=delays[-1]))
    delays.append(runner.run_once(previous_delay=delays[-1]))
    delays.append(runner.run_once(previous_delay=delays[-1]))
    assert delays[:3] == [20, 35, 35] and delays[3] <= 10


def test_the_settings_are_checked() -> None:
    assert LmsChangePollSettings.from_environment({}).enabled is False
    assert LmsChangePollSettings.from_environment({"RAVEN_LMS_CHANGE_POLL_ENABLED": "false"}).enabled is False
    with pytest.raises(FrappeRestSettingsError):
        LmsChangePollSettings.from_environment({"RAVEN_LMS_CHANGE_POLL_ENABLED": "yes"})
    with pytest.raises(FrappeRestSettingsError):
        LmsChangePollSettings(interval_seconds=60, lease_seconds=60)
    with pytest.raises(FrappeRestSettingsError):
        LmsChangePollSettings.from_environment({"RAVEN_LMS_CHANGE_POLL_INTERVAL_SECONDS": "1"})
