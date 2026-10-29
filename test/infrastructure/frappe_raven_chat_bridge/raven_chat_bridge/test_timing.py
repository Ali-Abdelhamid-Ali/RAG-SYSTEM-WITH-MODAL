"""Failure isolation for the bridge's low-volume timing records."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest


BRIDGE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def test_timing_sink_failure_does_not_break_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(BRIDGE))
    sys.modules.pop("raven_chat_bridge.timing", None)
    timing = importlib.import_module("raven_chat_bridge.timing")
    monkeypatch.setattr(timing, "_emit", lambda _payload: (_ for _ in ()).throw(OSError("log unavailable")))

    timing.BridgeTiming.start(source_id="source-1").record(stage="source_revision", status="stale_source")
