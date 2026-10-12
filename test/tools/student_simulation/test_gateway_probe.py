"""The in-gateway wake probe asks ``/readyz?probe=upstream`` and keeps pool states only."""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error

import pytest

from tools.student_simulation import gateway_probe


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the gateway probe must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


class _Response:
    def __init__(self, status: int, body: dict) -> None:
        self.status = status
        self._body = json.dumps(body).encode("utf-8")

    def read(self, limit: int = -1) -> bytes:
        return self._body[:limit] if limit >= 0 else self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def _run(urlopen) -> dict:
    out = io.StringIO()
    assert gateway_probe.main([], urlopen=urlopen, stdout=out) == 0
    return json.loads(out.getvalue())


def test_it_requests_readyz_with_probe_upstream_and_emits_pool_states_only() -> None:
    seen = []

    def urlopen(url, timeout):
        seen.append((url, timeout))
        return _Response(200, {"status": "ready", "verified": True, "detail": "secret text", "pools": {
            "chat": {"upstream": "ready", "circuit": "closed", "url": "https://modal.example/x?token=abc"},
            "embeddings": {"upstream": "ready", "circuit": "closed", "latency": 5},
        }})

    result = _run(urlopen)
    assert seen == [("http://127.0.0.1:8000/readyz?probe=upstream", gateway_probe.TIMEOUT_SECONDS)]
    assert result == {"status_code": 200, "verified": True, "pools": {
        "chat": {"upstream": "ready", "circuit": "closed"},
        "embeddings": {"upstream": "ready", "circuit": "closed"},
    }}


def test_a_503_body_is_reduced_to_upstream_and_circuit() -> None:
    body = json.dumps({"status": "not_ready", "pools": {
        "chat": {"upstream": "not_ready", "circuit": "closed", "error": "upstream said: a long message"},
        "bad name": {"upstream": "ready"},
        "rerank": {"upstream": "a long message with spaces", "circuit": None},
    }}).encode("utf-8")

    def urlopen(url, timeout):
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(body))

    assert _run(urlopen) == {"status_code": 503, "verified": False, "pools": {
        "chat": {"upstream": "not_ready", "circuit": "closed"},
        "rerank": {"upstream": "unknown", "circuit": "unknown"},
    }}


def test_an_unreachable_gateway_is_status_zero_and_a_garbled_body_has_no_pools() -> None:
    def unreachable(url, timeout):
        raise urllib.error.URLError("connection refused")

    assert _run(unreachable) == {"status_code": 0, "verified": False, "pools": {}}
    assert gateway_probe.reduce_readiness(200, b"not json") == {"status_code": 200, "verified": False, "pools": {}}
    assert gateway_probe.reduce_readiness(503, b'{"pools": [1, 2]}') == {"status_code": 503, "verified": False, "pools": {}}


@pytest.mark.parametrize("flag", [False, None, "true", 1])
def test_an_unverified_200_keeps_verified_false(flag) -> None:
    """A 200 answered from breaker state alone (probing not permitted) is not a woken model."""

    body = {"status": "ready", "pools": {"chat": {"upstream": "unverified", "circuit": "closed"}}}
    if flag is not None:
        body["verified"] = flag
    assert gateway_probe.reduce_readiness(200, json.dumps(body).encode("utf-8")) == {
        "status_code": 200, "verified": False, "pools": {"chat": {"upstream": "unverified", "circuit": "closed"}},
    }
