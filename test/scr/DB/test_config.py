"""Mirrors ``scr/DB/config.py`` without reading project environment files."""
from __future__ import annotations

import pytest

from scr.DB.config import (
    DIRECT_MODE,
    LOCAL_SSH_MODE,
    DatabaseConfigurationError,
    DatabaseSettings,
    run_mode_pool_defaults,
)

# A path that cannot exist, so ``from_environment`` reads only the mapping.
_MISSING_ENV_FILE = "/nonexistent/.env"
_URL = "mysql+pymysql://u:p@db.example.invalid/rag"


def test_from_environment_reads_only_database_keys(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=mysql+pymysql://u:p@127.0.0.1:3306/rag_nonrag_test_x\n"
        "UNRELATED_SECRET=must-not-be-read\n",
        encoding="utf-8",
    )
    settings = DatabaseSettings.from_environment({}, env_file=env_file)
    assert settings.database_url.endswith("/rag_nonrag_test_x")


def test_direct_mode_never_reads_database_url_from_env_file(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_URL=mysql+pymysql://u:p@example.invalid/db\n", encoding="utf-8")
    with pytest.raises(DatabaseConfigurationError, match="process environment"):
        DatabaseSettings.from_environment({"DATABASE_CONNECTION_MODE": DIRECT_MODE}, env_file=env_file)


def test_connection_modes_enforce_loopback_boundary() -> None:
    with pytest.raises(DatabaseConfigurationError, match="loopback"):
        DatabaseSettings("mysql+pymysql://u:p@example.invalid/db", connection_mode=LOCAL_SSH_MODE)
    with pytest.raises(DatabaseConfigurationError, match="non-loopback"):
        DatabaseSettings("mysql+pymysql://u:p@127.0.0.1/db", connection_mode=DIRECT_MODE)


def test_environment_process_values_override_file_and_reject_invalid_pool_or_mode(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=mysql+pymysql://u:p@127.0.0.1/file_db\nDB_POOL_SIZE=5\n",
        encoding="utf-8",
    )
    settings = DatabaseSettings.from_environment(
        {
            "DATABASE_URL": "mysql+pymysql://u:p@127.0.0.1/process_db",
            "DB_POOL_SIZE": "7",
            "DATABASE_CONNECTION_MODE": LOCAL_SSH_MODE,
        },
        env_file=env_file,
    )
    assert settings.database_url.endswith("/process_db")
    assert settings.pool_size == 7

    with pytest.raises(DatabaseConfigurationError, match="must be an integer"):
        DatabaseSettings.from_environment({"DATABASE_URL": "mysql+pymysql://u:p@127.0.0.1/db", "DB_POOL_SIZE": "many"}, env_file=env_file)
    with pytest.raises(DatabaseConfigurationError, match="local_ssh or direct"):
        DatabaseSettings.from_environment({"DATABASE_URL": "mysql+pymysql://u:p@127.0.0.1/db", "DATABASE_CONNECTION_MODE": "remote"}, env_file=env_file)


@pytest.mark.parametrize(
    ("url", "kwargs", "message"),
    [
        ("postgresql://u:p@127.0.0.1/db", {}, r"mysql\+pymysql"),
        ("mysql+pymysql://u:p@127.0.0.1", {}, "host and database"),
        ("mysql+pymysql://u:p@127.0.0.1/db", {"pool_size": True}, "positive"),
        ("mysql+pymysql://u:p@127.0.0.1/db", {"max_overflow": -1}, "non-negative"),
        ("mysql+pymysql://u:p@127.0.0.1/db", {"pool_recycle": True}, "non-negative"),
    ],
)
def test_settings_reject_invalid_driver_missing_database_and_boolean_pool_values(url, kwargs, message) -> None:
    with pytest.raises(DatabaseConfigurationError, match=message):
        DatabaseSettings(url, **kwargs)


# --- Pool size is a function of the run mode ------------------------------

def test_pool_defaults_follow_the_run_mode_and_stay_overridable() -> None:
    """One flat 5/10 pool fitted no process: the API under-sizes it per engine
    and the single-threaded library worker simply wasted four connections."""

    expected = {
        None: ("api", 5, 10),
        "api": ("api", 5, 10),
        "job-dispatcher": ("job-dispatcher", 2, 2),
        "library-worker": ("library-worker", 1, 0),
        "stream-relay": ("stream-relay", 1, 0),
    }
    for supplied, (mode, pool_size, max_overflow) in expected.items():
        environment = {"DATABASE_URL": _URL}
        if supplied is not None:
            environment["RAG_RUN_MODE"] = supplied
        settings = DatabaseSettings.from_environment(environment, env_file=_MISSING_ENV_FILE)
        assert (settings.run_mode, settings.pool_size, settings.max_overflow) == (
            mode, pool_size, max_overflow
        )
        assert run_mode_pool_defaults(supplied) == (pool_size, max_overflow)

    explicit = DatabaseSettings.from_environment(
        {
            "DATABASE_URL": _URL,
            "RAG_RUN_MODE": "library-worker",
            "DB_POOL_SIZE": "3",
            "DB_MAX_OVERFLOW": "4",
        },
        env_file=_MISSING_ENV_FILE,
    )
    assert (explicit.pool_size, explicit.max_overflow) == (3, 4)


def test_an_unknown_run_mode_is_a_configuration_error_not_a_silent_api_fallback() -> None:
    # Surrounding whitespace and case are normalized, as for the connection
    # mode; an unrecognized *name* is still refused.
    normalized = DatabaseSettings.from_environment(
        {"DATABASE_URL": _URL, "RAG_RUN_MODE": " Library-Worker "}, env_file=_MISSING_ENV_FILE
    )
    assert (normalized.run_mode, normalized.pool_size) == ("library-worker", 1)
    for invalid in ("worker", "gateway", "library worker", "modal-serving"):
        with pytest.raises(DatabaseConfigurationError, match="RAG_RUN_MODE"):
            DatabaseSettings.from_environment(
                {"DATABASE_URL": _URL, "RAG_RUN_MODE": invalid}, env_file=_MISSING_ENV_FILE
            )
    with pytest.raises(DatabaseConfigurationError, match="RAG_RUN_MODE"):
        DatabaseSettings(_URL, run_mode="library_worker")


def test_blank_run_mode_is_treated_as_unset() -> None:
    settings = DatabaseSettings.from_environment(
        {"DATABASE_URL": _URL, "RAG_RUN_MODE": "  "}, env_file=_MISSING_ENV_FILE
    )
    assert (settings.run_mode, settings.pool_size, settings.max_overflow) == ("api", 5, 10)
