"""Mirrors strict analytics payload contracts.

The model-run contract tests moved to ``test_model_run.py`` on 2026-10-11.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from scr.DB.schemas.analytics import AnalyticsWindow


def test_analytics_window_normalizes_utc_and_rejects_reversed_or_unbounded_windows() -> None:
    start = datetime(2026, 9, 30, 10, 0, 0, tzinfo=UTC)
    window = AnalyticsWindow(start_at=start, end_at=start + timedelta(hours=1), limit=31)
    assert window.start_at.tzinfo is UTC
    assert window.limit == 31

    with pytest.raises(ValidationError, match="after"):
        AnalyticsWindow(start_at=start, end_at=start)
    with pytest.raises(ValidationError, match="between 1 and 365"):
        AnalyticsWindow(start_at=start, end_at=start + timedelta(hours=1), limit=366)
