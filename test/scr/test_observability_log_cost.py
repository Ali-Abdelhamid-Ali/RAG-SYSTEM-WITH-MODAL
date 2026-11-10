"""``log_metric`` never sweeps every logger's cache per line (2026-11-10).

``Logger.setLevel`` clears the level cache of every logger in the process under
logging's global lock.  ``log_metric`` reconfigured its namespace on every call,
so each log line paid that sweep: 278k sweeps and 8% of a burst bench's CPU,
in the API, the dispatchers and the gateway alike.
"""
from __future__ import annotations

import logging

from scr import observability


def test_repeated_log_lines_do_not_call_set_level(monkeypatch) -> None:
    observability.log_metric("stage_end", stage="claimed", duration_ms=1, outcome="success")
    calls: list[str] = []
    real = logging.Logger.setLevel

    def counting(self: logging.Logger, level: int) -> None:
        calls.append(self.name)
        real(self, level)

    monkeypatch.setattr(logging.Logger, "setLevel", counting)
    for _ in range(50):
        observability.log_metric("stage_end", stage="claimed", duration_ms=1, outcome="success")
    assert calls == []
    assert observability.logger.level == logging.INFO


def test_a_changed_level_is_still_restored(monkeypatch) -> None:
    target = logging.getLogger("raven.cost_probe")
    target.setLevel(logging.WARNING)
    observability.configure_safe_namespace_logging("raven.cost_probe")
    assert target.level == logging.INFO and target.propagate is False
