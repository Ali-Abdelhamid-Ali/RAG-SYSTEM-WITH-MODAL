"""The LMS sync composition root (M13 T12): ``scr/integrations/lms_sync_app.py``.

Wiring only: the reader is built only when the sync is enabled, the service
gets the reader's transient error type, the notify requester lands on
``app.state.lms_sync_requester`` (the attribute T13's route reads), and the
LMS-enabled worker run mode hands the factory to the ordinary worker.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import scr.integrations.lms_sync_app as app_module
from scr.integrations.lms_reader import LmsReaderUnavailable
from scr.stores.library.lms_sync import LmsSyncJobRequester, LmsSyncService


class _Reader:
    def catalog_pages(self):
        return iter(())

    def lesson_content(self, lesson):  # pragma: no cover - never called here
        raise AssertionError

    def file_bytes(self, file, size, *, digest=None):  # pragma: no cover - never called here
        raise AssertionError


def test_a_disabled_sync_builds_nothing_and_reads_no_reader_setting() -> None:
    built: list[object] = []

    result = app_module.build_lms_sync(
        session_factory=lambda: None, originals=SimpleNamespace(), environ={},
        reader_factory=lambda: built.append("reader") or _Reader(),
    )

    assert result is None and built == []


def test_an_enabled_sync_binds_the_reader_and_its_transient_error() -> None:
    reader = _Reader()

    result = app_module.build_lms_sync(
        session_factory=lambda: None, originals=SimpleNamespace(),
        environ={"RAVEN_LMS_SYNC_ENABLED": "true", "RAVEN_LMS_SYNC_INTERVAL_SECONDS": "1800"},
        reader_factory=lambda: reader,
    )

    assert result is not None
    service, interval = result
    assert isinstance(service, LmsSyncService) and interval == 1800
    assert service._reader is reader
    assert service._transient == (LmsReaderUnavailable,)


def test_a_bad_setting_refuses_to_start() -> None:
    with pytest.raises(RuntimeError, match="RAVEN_LMS_SYNC_ENABLED"):
        app_module.build_lms_sync(
            session_factory=lambda: None, originals=SimpleNamespace(), environ={"RAVEN_LMS_SYNC_ENABLED": "1"},
            reader_factory=_Reader,
        )


ENABLED = {"RAVEN_LMS_SYNC_ENABLED": "true"}


def test_the_requester_is_installed_only_with_the_library_runtime() -> None:
    session_factory = lambda: None  # noqa: E731 - a stand-in; the requester is not called here
    mounted = SimpleNamespace(state=SimpleNamespace(rag_library_runtime=object(), raven_chat_session_factory=session_factory))
    app_module.install_lms_sync_requester(mounted, environ=ENABLED)
    assert isinstance(mounted.state.lms_sync_requester, LmsSyncJobRequester)
    assert callable(mounted.state.lms_sync_requester.request)

    unmounted = SimpleNamespace(state=SimpleNamespace(rag_library_runtime=None, raven_chat_session_factory=session_factory))
    app_module.install_lms_sync_requester(unmounted, environ=ENABLED)
    assert unmounted.state.lms_sync_requester is None


@pytest.mark.parametrize("environ", [{}, {"RAVEN_LMS_SYNC_ENABLED": "false"}])
def test_a_disabled_sync_installs_no_requester_even_with_the_library_runtime(environ) -> None:
    """No worker claims ``lms_sync`` while the sync is off, so the route must not accept a notice."""

    state = SimpleNamespace(rag_library_runtime=object(), raven_chat_session_factory=lambda: None)
    app_module.install_lms_sync_requester(SimpleNamespace(state=state), environ=environ)
    assert state.lms_sync_requester is None


def test_the_requester_reads_the_process_environment_by_default(monkeypatch) -> None:
    state = SimpleNamespace(rag_library_runtime=object(), raven_chat_session_factory=lambda: None)
    monkeypatch.delenv("RAVEN_LMS_SYNC_ENABLED", raising=False)
    app_module.install_lms_sync_requester(SimpleNamespace(state=state))
    assert state.lms_sync_requester is None
    monkeypatch.setenv("RAVEN_LMS_SYNC_ENABLED", "true")
    app_module.install_lms_sync_requester(SimpleNamespace(state=state))
    assert isinstance(state.lms_sync_requester, LmsSyncJobRequester)


def test_a_malformed_switch_refuses_api_startup_without_echoing_it() -> None:
    state = SimpleNamespace(rag_library_runtime=object(), raven_chat_session_factory=lambda: None)
    with pytest.raises(RuntimeError, match="RAVEN_LMS_SYNC_ENABLED") as raised:
        app_module.install_lms_sync_requester(SimpleNamespace(state=state), environ={"RAVEN_LMS_SYNC_ENABLED": "sure"})
    assert "sure" not in str(raised.value)


def test_the_run_mode_starts_the_ordinary_worker_with_the_lms_factory(monkeypatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        app_module.library_worker, "run_library_worker_from_environment",
        lambda **kwargs: calls.append(kwargs),
    )

    app_module.main([])

    assert calls == [{"lms_sync_factory": app_module.build_lms_sync}]
    with pytest.raises(SystemExit):
        app_module.main(["--provision-qdrant"])
