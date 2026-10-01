"""Lazy, narrowly scoped configuration for the optional chat store."""

from __future__ import annotations

from dataclasses import dataclass, field
from ipaddress import ip_address
from os import environ
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values
from sqlalchemy.engine import URL, make_url


PROJECT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class DatabaseConfigurationError(ValueError):
    """A deliberately non-sensitive database configuration error."""


LOCAL_SSH_MODE = "local_ssh"
DIRECT_MODE = "direct"
_CONNECTION_MODES = {LOCAL_SSH_MODE, DIRECT_MODE}


@dataclass(frozen=True)
class DatabaseSettings:
    """Validated settings used only when an engine is explicitly requested.

    The positional ``database_url`` argument is retained for existing callers.
    ``from_environment`` loads only DB keys from the process and ``.env``.
    ``DATABASE_CONNECTION_MODE=direct`` deliberately accepts ``DATABASE_URL``
    only from the process environment, never from this class's ``.env`` read.
    """

    database_url: str = field(repr=False)
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: int = 30
    pool_recycle: int = 1800
    connection_mode: str | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.database_url, str) or not self.database_url.strip():
            raise DatabaseConfigurationError("DATABASE_URL is required")
        try:
            url = make_url(self.database_url)
        except Exception:
            raise DatabaseConfigurationError("DATABASE_URL is not a valid database URL") from None
        if url.drivername != "mysql+pymysql":
            raise DatabaseConfigurationError("DATABASE_URL must use mysql+pymysql for MariaDB")
        if not url.host or not url.database:
            raise DatabaseConfigurationError("DATABASE_URL must include a host and database name")
        _validate_connection_mode(url, self.connection_mode)
        _positive_int(self.pool_size, "DB_POOL_SIZE")
        _non_negative_int(self.max_overflow, "DB_MAX_OVERFLOW")
        _positive_int(self.pool_timeout, "DB_POOL_TIMEOUT")
        _non_negative_int(self.pool_recycle, "DB_POOL_RECYCLE")

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str] | None = None,
        *,
        env_file: str | Path = PROJECT_ENV_FILE,
    ) -> "DatabaseSettings":
        """Load only DB keys, with process environment taking precedence.

        This avoids broadly parsing an application's ``.env`` and therefore
        cannot include unrelated tokens in a validation error.
        """

        supplied = environ if environment is None else environment
        file_values = _database_values_from_file(env_file)

        def value(name: str, default: str | None = None) -> str | None:
            candidate = supplied.get(name)
            return candidate if candidate is not None else file_values.get(name, default)

        connection_mode = value("DATABASE_CONNECTION_MODE")
        normalized_mode = _normalized_connection_mode(connection_mode)
        # A direct production process must receive its URL through its runtime
        # environment. This class does not fall back to a colocated .env file.
        database_url = supplied.get("DATABASE_URL") if normalized_mode == DIRECT_MODE else value("DATABASE_URL")
        if not database_url:
            if normalized_mode == DIRECT_MODE:
                raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE=direct requires DATABASE_URL in the process environment")
            raise DatabaseConfigurationError("DATABASE_URL is required")
        return cls(
            database_url=database_url,
            pool_size=_environment_int(value("DB_POOL_SIZE", "5"), "DB_POOL_SIZE"),
            max_overflow=_environment_int(value("DB_MAX_OVERFLOW", "10"), "DB_MAX_OVERFLOW"),
            pool_timeout=_environment_int(value("DB_POOL_TIMEOUT", "30"), "DB_POOL_TIMEOUT"),
            pool_recycle=_environment_int(value("DB_POOL_RECYCLE", "1800"), "DB_POOL_RECYCLE"),
            connection_mode=normalized_mode,
        )


def _database_values_from_file(env_file: str | Path) -> dict[str, str]:
    path = Path(env_file)
    if not path.is_file():
        return {}
    values = dotenv_values(path)
    names = {
        "DATABASE_CONNECTION_MODE",
        "DATABASE_URL",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT",
        "DB_POOL_RECYCLE",
    }
    return {name: value for name, value in values.items() if name in names and isinstance(value, str)}


def _normalized_connection_mode(value: str | None) -> str | None:
    if value is None:
        return None
    mode = value.strip().lower()
    if mode not in _CONNECTION_MODES:
        raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE must be local_ssh or direct")
    return mode


def _validate_connection_mode(url: URL, connection_mode: str | None) -> None:
    mode = _normalized_connection_mode(connection_mode)
    if mode is None:
        return
    try:
        host = (url.host or "").lower()
        # SQLAlchemy defers malformed-port validation until this property.
        _ = url.port
    except ValueError:
        raise DatabaseConfigurationError("DATABASE_URL is not a valid database URL") from None
    is_loopback = _is_loopback_host(host)
    if mode == LOCAL_SSH_MODE and not is_loopback:
        raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE=local_ssh requires a loopback DATABASE_URL")
    if mode == DIRECT_MODE and is_loopback:
        raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE=direct requires a non-loopback DATABASE_URL")


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _environment_int(value: str | None, name: str) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        raise DatabaseConfigurationError(f"{name} must be an integer") from None


def _positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise DatabaseConfigurationError(f"{name} must be positive")


def _non_negative_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DatabaseConfigurationError(f"{name} must be non-negative")
