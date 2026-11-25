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

# The four deployed run modes (``docs/env-contract.md`` §1).  ``gateway`` and
# ``modal-serving`` never hold a DATABASE_URL and therefore never build a pool.
API_MODE = "api"
JOB_DISPATCHER_MODE = "job-dispatcher"
LIBRARY_WORKER_MODE = "library-worker"
STREAM_RELAY_MODE = "stream-relay"
DEFAULT_RUN_MODE = API_MODE

# ``run mode -> (pool_size, max_overflow)``.
#
# One flat 5/10 for every process was wrong in both directions.  The API builds
# one engine per session factory, so the ceiling is multiplied by the number of
# engines a request path constructs, while the library worker is single-threaded
# and a five-connection pool is simply five idle MariaDB connections per
# container.  The stream relay does not require ``DATABASE_URL`` at all; if it
# is ever given one it must hold the smallest possible pool.  Both numbers stay
# explicitly overridable through ``DB_POOL_SIZE``/``DB_MAX_OVERFLOW``.
_RUN_MODE_POOL_DEFAULTS: dict[str, tuple[int, int]] = {
    # Concurrent HTTP requests, bounded by the server's own worker count.
    API_MODE: (5, 10),
    # The claim loops plus up to ``RAVEN_JOB_DISPATCH_CONCURRENCY`` in-flight
    # jobs (capacity plan 2026-11-09: up to 300).  Each job holds a connection
    # only for a short transaction, so 20 + 20 serve them; the dispatcher's
    # database threads default to this same total (``RAVEN_JOB_DB_THREADS``),
    # so a call waits for a thread, never for a connection.
    JOB_DISPATCHER_MODE: (20, 20),
    # Strictly one job at a time; a second connection is never useful.
    LIBRARY_WORKER_MODE: (1, 0),
    STREAM_RELAY_MODE: (1, 0),
}
_RUN_MODES = frozenset(_RUN_MODE_POOL_DEFAULTS)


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
    run_mode: str = DEFAULT_RUN_MODE
    connect_timeout: int = 10
    read_timeout: int = 30
    write_timeout: int = 30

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
        _normalized_run_mode(self.run_mode)
        _positive_int(self.pool_size, "DB_POOL_SIZE")
        _non_negative_int(self.max_overflow, "DB_MAX_OVERFLOW")
        _positive_int(self.pool_timeout, "DB_POOL_TIMEOUT")
        _non_negative_int(self.pool_recycle, "DB_POOL_RECYCLE")
        for name, timeout in (("DB_CONNECT_TIMEOUT", self.connect_timeout), ("DB_READ_TIMEOUT", self.read_timeout), ("DB_WRITE_TIMEOUT", self.write_timeout)):
            _positive_int(timeout, name)
            if timeout > 3600:
                raise DatabaseConfigurationError(f"{name} must not exceed 3600")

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
        run_mode = _normalized_run_mode(value("RAG_RUN_MODE"))
        default_pool_size, default_max_overflow = _RUN_MODE_POOL_DEFAULTS[run_mode]
        # A direct production process must receive its URL through its runtime
        # environment. This class does not fall back to a colocated .env file.
        database_url = supplied.get("DATABASE_URL") if normalized_mode == DIRECT_MODE else value("DATABASE_URL")
        if not database_url:
            if normalized_mode == DIRECT_MODE:
                raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE=direct requires DATABASE_URL in the process environment")
            raise DatabaseConfigurationError("DATABASE_URL is required")
        return cls(
            database_url=database_url,
            pool_size=_environment_int(value("DB_POOL_SIZE", str(default_pool_size)), "DB_POOL_SIZE"),
            max_overflow=_environment_int(
                value("DB_MAX_OVERFLOW", str(default_max_overflow)), "DB_MAX_OVERFLOW"
            ),
            pool_timeout=_environment_int(value("DB_POOL_TIMEOUT", "30"), "DB_POOL_TIMEOUT"),
            pool_recycle=_environment_int(value("DB_POOL_RECYCLE", "1800"), "DB_POOL_RECYCLE"),
            connect_timeout=_environment_int(value("DB_CONNECT_TIMEOUT", "10"), "DB_CONNECT_TIMEOUT"),
            read_timeout=_environment_int(value("DB_READ_TIMEOUT", "30"), "DB_READ_TIMEOUT"),
            write_timeout=_environment_int(value("DB_WRITE_TIMEOUT", "30"), "DB_WRITE_TIMEOUT"),
            connection_mode=normalized_mode,
            run_mode=run_mode,
        )


def _database_values_from_file(env_file: str | Path) -> dict[str, str]:
    path = Path(env_file)
    if not path.is_file():
        return {}
    values = dotenv_values(path)
    names = {
        "DATABASE_CONNECTION_MODE",
        "DATABASE_URL",
        "RAG_RUN_MODE",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT",
        "DB_POOL_RECYCLE",
        "DB_CONNECT_TIMEOUT",
        "DB_READ_TIMEOUT",
        "DB_WRITE_TIMEOUT",
    }
    return {name: value for name, value in values.items() if name in names and isinstance(value, str)}


def _normalized_connection_mode(value: str | None) -> str | None:
    if value is None:
        return None
    mode = value.strip().lower()
    if mode not in _CONNECTION_MODES:
        raise DatabaseConfigurationError("DATABASE_CONNECTION_MODE must be local_ssh or direct")
    return mode


def _normalized_run_mode(value: str | None) -> str:
    """Default to ``api``; reject an unknown mode rather than guessing a pool."""

    if value is None:
        return DEFAULT_RUN_MODE
    mode = value.strip().lower()
    if not mode:
        return DEFAULT_RUN_MODE
    if mode not in _RUN_MODES:
        raise DatabaseConfigurationError(
            "RAG_RUN_MODE must be api, job-dispatcher, library-worker or stream-relay"
        )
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
