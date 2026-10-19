"""Behavior contracts for the shared versioned health routes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from scr.controllers.basecontroller import DependencyUnavailable
from scr.routes import base


def _request(*, probe=None, development: bool = False, request_id: str = "trace-health") -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(
            rag_readiness_probe=probe,
            rag_development_mode_enabled=development,
        )
    )
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/health/ready",
            "raw_path": b"/v1/health/ready",
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "app": app,
            "state": {"request_id": request_id},
        }
    )


def test_live_and_ready_report_only_after_the_configured_probe_succeeds() -> None:
    calls: list[str] = []

    assert asyncio.run(base.live()).status == "ok"
    assert asyncio.run(base.ready(_request(probe=lambda: calls.append("probed")))).status == "ready"
    assert calls == ["probed"]


def test_ready_fails_closed_when_no_probe_is_installed() -> None:
    with pytest.raises(DependencyUnavailable, match="not initialized"):
        asyncio.run(base.ready(_request()))


def test_ready_logs_only_safe_failure_metadata_and_returns_a_safe_production_error(monkeypatch) -> None:
    emitted: list[tuple[str, tuple[object, ...]]] = []

    def fail() -> None:
        raise RuntimeError("mysql://student:secret@db.internal/rag")

    monkeypatch.setattr(base.logger, "warning", lambda template, *args: emitted.append((template, args)))

    with pytest.raises(DependencyUnavailable) as error:
        asyncio.run(base.ready(_request(probe=fail, request_id="trace-safe-health")))

    assert error.value.message == "RAG dependencies are not ready"
    assert emitted == [
        (
            "rag_readiness_request_failed request_id=%s failure_type=%s",
            ("trace-safe-health", "RuntimeError"),
        )
    ]
    assert "secret" not in repr(emitted)


def test_ready_never_echoes_a_dependency_error_even_in_development(monkeypatch) -> None:
    """The retired ``rag_development_mode_enabled`` branch appended the probe's
    exception text to the 503 detail.  No production writer set the flag, and
    the text can carry a DSN or a URL on a route that needs no credential, so
    the detail is constant in every mode."""

    monkeypatch.setattr(base.logger, "warning", lambda *_args: None)

    def fail() -> None:
        raise RuntimeError("http://qdrant.internal:6333 mysql://student:secret@db.internal/rag")

    with pytest.raises(DependencyUnavailable) as error:
        asyncio.run(base.ready(_request(probe=fail, development=True)))
    assert error.value.message == "RAG dependencies are not ready"
