"""Mirrors ``scr/DB/config.py`` without reading project environment files."""
from __future__ import annotations

import pytest

from scr.DB.config import DIRECT_MODE, LOCAL_SSH_MODE, DatabaseConfigurationError, DatabaseSettings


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
