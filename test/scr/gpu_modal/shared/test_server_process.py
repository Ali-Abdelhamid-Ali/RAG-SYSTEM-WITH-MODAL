from __future__ import annotations

from urllib.error import HTTPError

import pytest

from scr.gpu_modal.shared import server_process


class _Process:
    def __init__(self, returncode=None):
        self.returncode = returncode

    def poll(self):
        return self.returncode


def test_wait_for_server_rejects_an_engine_that_exits_before_health() -> None:
    with pytest.raises(RuntimeError, match="exited during startup with code 7"):
        server_process.wait_for_server(_Process(7), 8000, 1, engine="medmo")


def test_wait_for_server_returns_only_after_http_200(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(server_process, "urlopen", lambda *_args, **_kwargs: _Response())

    server_process.wait_for_server(_Process(), 8000, 1, engine="medmo")


def test_wait_for_server_treats_non_200_health_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"value": 0.0}
    monkeypatch.setattr(server_process.time, "monotonic", lambda: clock["value"])
    monkeypatch.setattr(server_process.time, "sleep", lambda _seconds: clock.__setitem__("value", 1.1))
    monkeypatch.setattr(server_process, "urlopen", lambda *_args, **_kwargs: (_ for _ in ()).throw(HTTPError("url", 503, "no", {}, None)))

    with pytest.raises(TimeoutError, match="did not become healthy"):
        server_process.wait_for_server(_Process(), 8000, 1, engine="medmo")
