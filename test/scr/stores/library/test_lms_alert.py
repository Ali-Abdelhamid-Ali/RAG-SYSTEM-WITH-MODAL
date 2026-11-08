"""LMS sync options, the failure event and the optional Raven DM alert (release 2026-11-08, C2)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.integrations.lms_sync_alert import RavenDmAlert, build_lms_sync_alert
from scr.stores.library import worker as worker_module
from scr.stores.library.contracts import ClaimedLibraryJob, LibraryConflict, LmsSyncOptions
from scr.stores.library.lms_alert import LMS_SYNC_ALERT_TEXT, LmsSyncAlertSettings, ThrottledLmsSyncAlert


def test_options_round_trip_merge_and_reject_garbage() -> None:
    options = LmsSyncOptions(force_restage=True)
    assert LmsSyncOptions.from_json(options.to_json()) == options
    assert LmsSyncOptions.from_json(None) is None
    assert options.merged(LmsSyncOptions(confirm_mass_withdrawal=True)) == LmsSyncOptions(True, True)
    assert not LmsSyncOptions().any()
    for raw in ("{}", '{"force_restage":true}', '{"confirm_mass_withdrawal":1,"force_restage":false}', "[]", "x"):
        with pytest.raises(LibraryConflict):
            LmsSyncOptions.from_json(raw)
    with pytest.raises(LibraryConflict):
        LmsSyncOptions(force_restage="yes")  # type: ignore[arg-type]


def test_alert_is_locked_by_default_and_settings_are_bounded() -> None:
    assert not LmsSyncAlertSettings.from_environment({}).enabled
    assert build_lms_sync_alert(SimpleNamespace(mode="rest"), environ={}) is None
    read = LmsSyncAlertSettings.from_environment({
        "RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL": "dm-1", "RAG_LMS_SYNC_ALERT_MIN_INTERVAL_SECONDS": "600",
    })
    assert read.enabled and read.min_interval_seconds == 600
    for env in ({"RAG_LMS_SYNC_ALERT_MIN_INTERVAL_SECONDS": "5"}, {"RAG_LMS_SYNC_ALERT_MIN_INTERVAL_SECONDS": "x"}):
        with pytest.raises(ValueError):
            LmsSyncAlertSettings.from_environment(env)


def test_the_dm_alert_posts_a_fixed_text_and_is_throttled() -> None:
    sent: list[tuple[str, str]] = []
    client = SimpleNamespace(send_message=lambda channel, text: sent.append((channel, text)))
    integration = SimpleNamespace(mode="rest", rest_client=lambda: client)
    alert = build_lms_sync_alert(integration, environ={"RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL": "dm-1"})
    assert alert is not None
    alert("lms_catalogue_suspicious")
    alert("lms_catalogue_suspicious")
    assert sent == [("dm-1", LMS_SYNC_ALERT_TEXT.format(code="lms_catalogue_suspicious"))]


def test_throttle_reopens_after_the_interval_and_a_delivery_error_is_swallowed() -> None:
    now = [0.0]
    calls: list[str] = []

    def deliver(code: str) -> None:
        calls.append(code)
        raise RuntimeError("channel down")

    alert = ThrottledLmsSyncAlert(deliver, min_interval_seconds=100, clock=lambda: now[0])
    alert("a")
    now[0] = 50
    alert("b")
    now[0] = 101
    alert("c")
    assert calls == ["a", "c"]


def test_a_failed_lms_sync_logs_an_error_event_and_alerts_without_raising(caplog) -> None:
    job = ClaimedLibraryJob(uuid4(), None, None, "lms_sync", 1, 2)
    alerts: list[str] = []
    with caplog.at_level(logging.ERROR, logger="raven.library.worker"):
        worker_module._report_lms_sync_failed(job, failure_code="lms_unavailable", retryable=True, alert=alerts.append)
    assert any("lms_sync_failed" in r.message and "lms_unavailable" in r.message and r.levelno == logging.ERROR for r in caplog.records)
    assert alerts == ["lms_unavailable"]

    def broken(code: str) -> None:
        raise RuntimeError("x")

    worker_module._report_lms_sync_failed(job, failure_code="x", retryable=False, alert=broken)


def test_raven_dm_alert_sends_through_the_assistant_client() -> None:
    seen: list[tuple] = []
    RavenDmAlert(SimpleNamespace(send_message=lambda *a: seen.append(a)), channel_id="c")("code1")
    assert seen == [("c", LMS_SYNC_ALERT_TEXT.format(code="code1"))]
