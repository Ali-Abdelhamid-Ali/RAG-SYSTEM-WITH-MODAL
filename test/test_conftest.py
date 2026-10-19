"""Mirrors non-RAG fixture safety in `test/conftest.py`."""
from __future__ import annotations

import pytest

from test.conftest import SYNTHETIC_CONFIRMATION, _synthetic_target_from_url


def test_synthetic_target_refuses_missing_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NON_RAG_MARIADB_CONFIRM", raising=False)
    with pytest.raises(pytest.UsageError, match="synthetic-only"):
        _synthetic_target_from_url("mysql+pymysql://u:p@127.0.0.1/rag_nonrag_test_demo")


def test_synthetic_target_refuses_nonisolated_host_and_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NON_RAG_MARIADB_CONFIRM", SYNTHETIC_CONFIRMATION)
    with pytest.raises(pytest.UsageError, match="host"):
        _synthetic_target_from_url("mysql+pymysql://u:p@db.example.invalid/rag_nonrag_test_demo")
    with pytest.raises(pytest.UsageError, match="rag_nonrag_test_"):
        _synthetic_target_from_url("mysql+pymysql://u:p@127.0.0.1/university")


def test_synthetic_target_refuses_process_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "mysql+pymysql://u:p@127.0.0.1/rag_nonrag_test_demo"
    monkeypatch.setenv("NON_RAG_MARIADB_CONFIRM", SYNTHETIC_CONFIRMATION)
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(pytest.UsageError, match="process DATABASE_URL"):
        _synthetic_target_from_url(url)
