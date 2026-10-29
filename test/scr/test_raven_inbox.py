"""``python -m scr.raven_inbox`` (WS2): the API composition's lifespan, then the inbox loop."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import anyio
import pytest

import scr.raven_inbox as entry
from scr.integrations.frappe_rest.composition import RavenIntegration
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from test.scr.integrations.frappe_rest._fake_frappe import FakeFrappe


def _app(events: list[str]):
    @asynccontextmanager
    async def lifespan(_app):
        events.append("startup")
        try:
            yield
        finally:
            events.append("shutdown")

    return SimpleNamespace(router=SimpleNamespace(lifespan_context=lifespan), state=SimpleNamespace())


def test_the_entry_point_refuses_the_legacy_mode_inside_the_lifespan(monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(entry, "create_app", lambda: _app(events))
    monkeypatch.setattr(entry, "raven_integration_for", lambda _app: RavenIntegration(mode="legacy_bridge"))
    with pytest.raises(RuntimeError, match="RAVEN_INTEGRATION_MODE=rest"):
        anyio.run(entry.run_raven_inbox_from_environment)
    assert events == ["startup", "shutdown"]


def test_a_disabled_inbox_exits_without_building_anything(monkeypatch) -> None:
    events: list[str] = []
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client(),
                                   inbox_settings=RavenInboxSettings(enabled=False))
    monkeypatch.setattr(entry, "create_app", lambda: _app(events))
    monkeypatch.setattr(entry, "raven_integration_for", lambda _app: integration)
    monkeypatch.setattr(entry, "build_raven_inbox", lambda *_a, **_k: pytest.fail("built while disabled"))
    anyio.run(entry.run_raven_inbox_from_environment)
    assert events == ["startup", "shutdown"]


def test_the_loop_runs_until_its_stop_event(monkeypatch) -> None:
    events: list[str] = []
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())

    class _Service:
        async def run(self, stop):
            events.append("running")
            stop.set()

    monkeypatch.setattr(entry, "create_app", lambda: _app(events))
    monkeypatch.setattr(entry, "raven_integration_for", lambda _app: integration)
    monkeypatch.setattr(entry, "build_raven_inbox", lambda app, *, integration: SimpleNamespace(service=_Service()))
    anyio.run(entry.run_raven_inbox_from_environment)
    assert events == ["startup", "running", "shutdown"]
