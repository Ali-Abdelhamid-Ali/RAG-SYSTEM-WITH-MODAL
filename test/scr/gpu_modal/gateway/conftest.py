"""Every gateway test drives fake upstreams; none may open a real socket.

The repository's usual idiom patches ``httpx.Client.send``/``AsyncClient.send``,
which would also break the injected fake transports these tests route through
and ``TestClient`` (itself an ``httpx.Client``).  Patching the two *real*
transport implementations instead fails on an actual network attempt while
leaving ``MockTransport``, ``_RecordingTransport`` and ``TestClient`` working.
This is a socket guard only: it installs no paid-call allocation of any kind.
"""

from __future__ import annotations

import httpx
import pytest


@pytest.fixture(autouse=True)
def _gateway_tests_never_open_a_real_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a gateway test reached a real HTTP transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
