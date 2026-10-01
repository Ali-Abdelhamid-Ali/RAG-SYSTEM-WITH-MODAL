from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from starlette.requests import Request

import scr.integrations.local_analytics_service as local_analytics


def _request(app: FastAPI) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/analytics/summary",
            "raw_path": b"/v1/analytics/summary",
            "query_string": b"",
            "headers": [(b"host", b"localhost")],
            "client": ("127.0.0.1", 12345),
            "server": ("localhost", 80),
            "app": app,
        }
    )


def test_session_factory_is_explicitly_local_and_returns_not_found_when_absent() -> None:
    app = FastAPI()
    request = _request(app)
    try:
        local_analytics._session_factory(request)
    except HTTPException as error:
        assert error.status_code == 404
        assert error.detail == "not_found"
    else:  # pragma: no cover - assertion guard
        raise AssertionError("missing factory was accepted")

    factory = object()
    app.state.local_dev_analytics_session_factory = factory
    assert local_analytics._session_factory(request) is factory


def test_local_summary_derives_digest_after_loopback_validation_without_owner_input(monkeypatch) -> None:
    app = FastAPI()
    app.state.local_dev_analytics_session_factory = lambda: object()
    request = _request(app)
    calls: dict[str, object] = {}
    report = {"questions": 2, "model_runs": {"count": 1}}

    class _ReportService:
        def __init__(self, *, session_factory) -> None:
            calls["factory"] = session_factory

        async def summary(self, **kwargs):
            calls["summary"] = kwargs
            return report

    import scr.integrations.analytics_reporting as reporting

    settings = SimpleNamespace(cookie_key="k" * 32, trusted_docker_peer=None)
    monkeypatch.setattr(local_analytics, "_runtime", lambda _request: (settings, object(), object(), object()))
    monkeypatch.setattr(
        local_analytics,
        "_loopback_request",
        lambda _request, **kwargs: calls.setdefault("loopback", kwargs),
    )
    monkeypatch.setattr(local_analytics, "_digest_from_cookie", lambda value, key: f"digest:{value}:{key}")
    monkeypatch.setattr(reporting, "AnalyticsReportService", _ReportService)
    start_at = datetime(2026, 10, 1, tzinfo=UTC)
    end_at = start_at + timedelta(hours=1)

    actual = asyncio.run(
        local_analytics.local_analytics_summary(
            request=request,
            start_at=start_at,
            end_at=end_at,
            limit=12,
            session="cookie-value",
        )
    )

    assert actual is report
    assert calls["loopback"] == {"state_changing": False, "trusted_docker_peer": None}
    assert calls["summary"] == {
        "start_at": start_at,
        "end_at": end_at,
        "limit": 12,
        "dev_session_digest": "digest:cookie-value:" + ("k" * 32),
    }
    assert "owner_user_id" not in calls["summary"]


def test_local_summary_maps_invalid_report_window_to_safe_validation_error(monkeypatch) -> None:
    app = FastAPI()
    app.state.local_dev_analytics_session_factory = lambda: object()
    request = _request(app)

    class _ReportService:
        def __init__(self, **_kwargs) -> None:
            pass

        async def summary(self, **_kwargs):
            raise ValueError("window outside policy")

    import scr.integrations.analytics_reporting as reporting

    settings = SimpleNamespace(cookie_key="k" * 32, trusted_docker_peer=None)
    monkeypatch.setattr(local_analytics, "_runtime", lambda _request: (settings, object(), object(), object()))
    monkeypatch.setattr(local_analytics, "_loopback_request", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(local_analytics, "_digest_from_cookie", lambda *_args: "d" * 64)
    monkeypatch.setattr(reporting, "AnalyticsReportService", _ReportService)
    with_exception = None
    try:
        asyncio.run(
            local_analytics.local_analytics_summary(
                request=request,
                start_at=datetime(2026, 10, 1, tzinfo=UTC),
                end_at=datetime(2026, 10, 2, tzinfo=UTC),
                limit=1,
                session="valid-cookie",
            )
        )
    except HTTPException as error:
        with_exception = error
    assert with_exception is not None
    assert with_exception.status_code == 422
    assert with_exception.detail == "invalid_report_window"


def test_install_local_analytics_routes_requires_explicit_local_profile(monkeypatch) -> None:
    class _App:
        def __init__(self) -> None:
            self.routers: list[object] = []

        def include_router(self, value) -> None:
            self.routers.append(value)

    disabled, enabled = _App(), _App()
    monkeypatch.setattr(local_analytics, "local_anonymous_enabled", lambda: False)
    local_analytics.install_local_analytics_routes(disabled)
    monkeypatch.setattr(local_analytics, "local_anonymous_enabled", lambda: True)
    local_analytics.install_local_analytics_routes(enabled)

    assert disabled.routers == []
    assert enabled.routers == [local_analytics.router]
