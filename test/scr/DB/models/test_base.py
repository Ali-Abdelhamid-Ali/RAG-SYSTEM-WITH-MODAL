"""Mirrors UTC helpers in ``scr/DB/models/base.py``."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.dialects import mysql

from scr.DB.models.base import UTC_DATETIME, normalize_utc, utc_now, utc_timestamp


def test_utc_helpers_use_utc_values_and_mariadb_microseconds() -> None:
    assert utc_now().tzinfo is None
    assert normalize_utc(datetime(2026, 1, 1)).tzinfo is UTC
    assert "UTC_TIMESTAMP(6)" in str(utc_timestamp().compile(dialect=mysql.dialect()))
    assert "DATETIME" in str(UTC_DATETIME.compile(dialect=mysql.dialect()))
