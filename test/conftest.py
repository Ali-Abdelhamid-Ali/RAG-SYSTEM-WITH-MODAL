"""Safety rails shared by the standalone non-RAG verification suite.

The suite never reads DATABASE_URL. MariaDB coverage needs a separately
provisioned disposable schema, a private mode-0600 config file, and a sentinel
table created by the disposable test bootstrap.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from os import environ
from pathlib import Path
from stat import S_IMODE
from urllib.parse import urlparse

import pytest


SYNTHETIC_SCHEMA_PREFIX = "rag_nonrag_test_"
SYNTHETIC_CONFIRMATION = "synthetic-only"
SYNTHETIC_SENTINEL_TABLE = "rag_nonrag_test_sentinel"
# This is the only non-loopback DNS name accepted. It must name the disposable
# container created specifically for this suite, never a shared application DB.
SYNTHETIC_MARIADB_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "rag-nonrag-mariadb"})
OWNED_NATIVE_TABLES_IN_DELETE_ORDER = (
    "training_examples",
    "message_feedback",
    "chat_events",
    "retrieval_results",
    "model_runs",
    "rag_chat_jobs",
    "user_memory_facts",
)


@dataclass(frozen=True)
class SyntheticMariaDBTarget:
    """A separately provisioned MariaDB schema suitable for destructive tests."""

    url: str = field(repr=False)
    database: str
    host: str
    sentinel_table: str = SYNTHETIC_SENTINEL_TABLE


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("non-rag-isolation")
    group.addoption(
        "--non-rag-mariadb-config",
        action="store",
        default=None,
        help="Mode-0600 JSON config for the dedicated disposable MariaDB schema.",
    )


def _load_private_config(path_value: str | None) -> str:
    path = Path(path_value or environ.get("NON_RAG_MARIADB_CONFIG", ""))
    if not path_value and "NON_RAG_MARIADB_CONFIG" not in environ:
        raise pytest.UsageError("MariaDB tests require --non-rag-mariadb-config")
    try:
        stat = path.stat()
    except OSError as error:
        raise pytest.UsageError("non-RAG MariaDB config is unavailable") from error
    if not path.is_file() or S_IMODE(stat.st_mode) & 0o077:
        raise pytest.UsageError("non-RAG MariaDB config must be a mode-0600 regular file")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise pytest.UsageError("non-RAG MariaDB config must contain valid JSON") from error
    url = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(url, str):
        raise pytest.UsageError("non-RAG MariaDB config requires a string url")
    return url


def _synthetic_target_from_url(url: str | None) -> SyntheticMariaDBTarget:
    if environ.get("NON_RAG_MARIADB_CONFIRM") != SYNTHETIC_CONFIRMATION:
        raise pytest.UsageError("MariaDB tests require NON_RAG_MARIADB_CONFIRM=synthetic-only")
    if not url:
        raise pytest.UsageError("MariaDB tests require an isolated configuration")
    parsed = urlparse(url)
    database = parsed.path.lstrip("/")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"mysql+pymysql", "mysql"}:
        raise pytest.UsageError("non-RAG MariaDB URL must use mysql+pymysql or mysql")
    if host not in SYNTHETIC_MARIADB_HOSTS:
        raise pytest.UsageError("non-RAG MariaDB host is not an approved disposable target")
    if not database.startswith(SYNTHETIC_SCHEMA_PREFIX):
        raise pytest.UsageError(f"non-RAG MariaDB schema must start with {SYNTHETIC_SCHEMA_PREFIX!r}")
    if url == environ.get("DATABASE_URL"):
        raise pytest.UsageError("refusing the process DATABASE_URL for non-RAG tests")
    return SyntheticMariaDBTarget(url=url, database=database, host=host)


@pytest.fixture
def synthetic_mariadb_target(request: pytest.FixtureRequest) -> SyntheticMariaDBTarget:
    """Return the explicitly named disposable target; never opens a connection."""

    configured = request.config.getoption("--non-rag-mariadb-config") or environ.get("NON_RAG_MARIADB_CONFIG")
    if not configured:
        pytest.skip("disposable MariaDB was not configured for this non-RAG run")
    return _synthetic_target_from_url(_load_private_config(configured))

@pytest.fixture
def synthetic_mariadb_engine(request: pytest.FixtureRequest, synthetic_mariadb_target: SyntheticMariaDBTarget):
    """Open only the guarded disposable target and verify its test sentinel."""

    from sqlalchemy import create_engine, inspect, text

    engine = create_engine(synthetic_mariadb_target.url, hide_parameters=True, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            if not inspect(connection).has_table(synthetic_mariadb_target.sentinel_table):
                raise pytest.UsageError("non-RAG MariaDB target is missing its disposable sentinel")
            marker = connection.execute(
                text(f"SELECT purpose FROM {synthetic_mariadb_target.sentinel_table} WHERE id = 1")
            ).scalar_one_or_none()
            if marker != SYNTHETIC_CONFIRMATION:
                raise pytest.UsageError("non-RAG MariaDB sentinel does not confirm synthetic-only use")
        yield engine
    finally:
        engine.dispose()

@pytest.fixture
def migrated_native_schema(
    monkeypatch: pytest.MonkeyPatch,
    synthetic_mariadb_engine,
    synthetic_mariadb_target: SyntheticMariaDBTarget,
):
    """Upgrade only the guarded fixture schema to the current native head."""

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text

    from scr.DB.config import DatabaseSettings

    root = Path(__file__).resolve().parents[1]
    settings = DatabaseSettings(synthetic_mariadb_target.url)
    monkeypatch.setattr(
        DatabaseSettings,
        "from_environment",
        classmethod(lambda cls, *args, **kwargs: settings),
    )
    # Serialize migrations and destructive cleanup across every function that
    # targets this one explicitly guarded schema.  The lock starts *before*
    # Alembic so a concurrent function can neither observe nor mutate a
    # half-upgraded native head.
    lock_name = "rag_nonrag_test_cleanup_" + hashlib.sha256(
        synthetic_mariadb_target.database.encode("utf-8")
    ).hexdigest()[:24]
    lock_connection = synthetic_mariadb_engine.connect()
    acquired = False
    try:
        acquired = lock_connection.execute(text("SELECT GET_LOCK(:name, 5)"), {"name": lock_name}).scalar_one() == 1
        if not acquired:
            raise pytest.UsageError("disposable MariaDB test cleanup lock is unavailable")
        # This opt-in applies only to the independently guarded fixture schema.
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
        monkeypatch.setenv("RAVEN_LEGACY_PROJECTION_RETIRE", "1")
        command.upgrade(Config(str(root / "alembic.ini")), "head")
        with synthetic_mariadb_engine.begin() as connection:
            tables = set(inspect(connection).get_table_names())
            assert {"tabUser", SYNTHETIC_SENTINEL_TABLE, "rag_alembic_version", *OWNED_NATIVE_TABLES_IN_DELETE_ORDER} <= tables
            for table in OWNED_NATIVE_TABLES_IN_DELETE_ORDER:
                connection.execute(text(f"DELETE FROM {table}"))
            connection.execute(
                text(
                    "INSERT IGNORE INTO tabUser (name) VALUES "
                    "('synthetic.student@example.invalid'), "
                    "('synthetic.reviewer@example.invalid')"
                )
            )
        try:
            yield synthetic_mariadb_engine
        finally:
            # A failed assertion leaves no rows for a later function.  The
            # guarded sentinel, schema prefix, and held advisory lock make
            # this destructive reset safe for this fixture only.
            with synthetic_mariadb_engine.begin() as connection:
                for table in OWNED_NATIVE_TABLES_IN_DELETE_ORDER:
                    connection.execute(text(f"DELETE FROM {table}"))
    finally:
        try:
            if acquired:
                lock_connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name})
            lock_connection.rollback()
        finally:
            lock_connection.close()
