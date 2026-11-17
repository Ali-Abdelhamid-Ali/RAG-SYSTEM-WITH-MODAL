"""Safety rails shared by the standalone non-RAG verification suite.

The suite never reads DATABASE_URL. MariaDB coverage needs a separately
provisioned disposable schema, a private mode-0600 config file, and a sentinel
table created by the disposable test bootstrap.

Provision that target with ``tools/dev/provision_non_rag_mariadb.py up``; it
creates a dedicated throwaway container, a fresh prefix-guarded schema and the
mode-0600 credential this file requires.

This module deliberately declares no autouse fixture.  In particular it must
never install a process-wide paid-call allocation: a global ledger envelope
here would silently permit paid dispatch for every test in the suite.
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

# 2026-11-05: a test run must never send traces to the production LangSmith
# project.  ``scr/main.py`` calls ``load_dotenv()`` at import, and a local
# ``.env`` may switch ambient LangChain/LangGraph tracing on (59 ingestion
# traces from a local run reached the production project).  Set before any
# test module imports the app; ``load_dotenv`` never overrides a set variable.
# Module level, not a fixture (no autouse fixture in this file, see above).
environ["PYTHON_DOTENV_DISABLED"] = "1"
environ["LANGSMITH_TRACING"] = "false"
environ["LANGCHAIN_TRACING_V2"] = "false"


SYNTHETIC_SCHEMA_PREFIX = "rag_nonrag_test_"
SYNTHETIC_CONFIRMATION = "synthetic-only"
SYNTHETIC_SENTINEL_TABLE = "rag_nonrag_test_sentinel"
# This is the only non-loopback DNS name accepted. It must name the disposable
# container created specifically for this suite, never a shared application DB.
SYNTHETIC_MARIADB_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "rag-nonrag-mariadb"})
# ``rag_library_audit``, ``training_examples``, ``chat_events`` and
# ``model_runs`` were dropped by ``20261016_drop_trace_tables`` (M8.2).
OWNED_NATIVE_TABLES_IN_DELETE_ORDER = (
    "rag_retirement_completions",
    "rag_retirement_trace_scope_receipts", "rag_retirement_trace_receipts",
    "rag_retirement_trace_provider_inventory", "rag_retirement_trace_inventory",
    "rag_retirement_raven_receipts", "rag_retirement_raven_manifest",
    "rag_retirement_sql_receipts", "rag_retirement_cache_drains", "rag_retirement_checkpoint_receipts",
    "rag_retirement_semantic_receipts", "rag_mobile_image_reservations", "rag_private_upload_reservations",
    "rag_identity_retirement_operations", "rag_identity_retirement_subjects", "rag_checkpoint_ownership",
    "rag_mobile_assistant_turns",
    "rag_raven_inbox_cursors",
    "rag_student_feedback_events",
    "rag_browser_auth_access",
    "rag_browser_auth_refresh",
    "rag_browser_auth_families",
    "rag_browser_auth_identities",
    "rag_browser_auth_transactions",
    "rag_library_search_leases",
    "rag_library_resource_key_aliases",
    "rag_library_jobs",
    "rag_library_versions",
    "rag_library_resources",
    "rag_library_nodes",
    "message_feedback",
    "retrieval_results",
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


MARIADB_MARKER = "non_rag_mariadb"
# A test carrying the marker must actually reach the guarded target.  One of
# these fixtures is the only way to get there, so a marked test without one
# would assert against nothing and still report a pass.
MARIADB_HARNESS_FIXTURES = frozenset(
    {"synthetic_mariadb_target", "synthetic_mariadb_engine", "migrated_native_schema"}
)
# Set this in CI (or locally, to prove a run really exercised MariaDB).  With
# it set and no schema configured, collection fails instead of skipping, so a
# green job can never mean "the MariaDB set quietly did not run".
MARIADB_REQUIRED_ENV = "NON_RAG_MARIADB_REQUIRED"
_SKIP_REASON = (
    "no disposable MariaDB schema is configured: this test did NOT run. "
    "Provision one with `python tools/dev/provision_non_rag_mariadb.py up`, then "
    "`eval \"$(python tools/dev/provision_non_rag_mariadb.py env)\"`. "
    f"Set {MARIADB_REQUIRED_ENV}=1 to make an unconfigured run fail instead of skip."
)


_MARIADB_SELECTED: pytest.StashKey[int] = pytest.StashKey[int]()
_MARIADB_SKIPPED: pytest.StashKey[int] = pytest.StashKey[int]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("non-rag-isolation")
    group.addoption(
        "--non-rag-mariadb-config",
        action="store",
        default=None,
        help="Mode-0600 JSON config for the dedicated disposable MariaDB schema.",
    )


def _configured_mariadb_config(config: pytest.Config) -> str:
    return config.getoption("--non-rag-mariadb-config") or environ.get("NON_RAG_MARIADB_CONFIG") or ""


def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Make the MariaDB set either run or visibly skip -- never quietly pass.

    Two separate failure modes are closed here:

    1. A marked test that forgot to request a harness fixture.  Without this
       check it would execute with no database at all and report a pass, which
       is worse than having no test, because it looks like coverage.
    2. An unconfigured run.  Every marked test is skipped with one explicit
       reason naming the provisioning command, rather than relying on each
       fixture to skip itself.  ``-ra`` is already in ``addopts``, so the
       reason is printed, and ``pytest_terminal_summary`` below states the
       census so a reader cannot overlook it.
    """

    # A test that requests a harness fixture IS a MariaDB test whether or not
    # its author remembered the marker.  Marking it here keeps the census
    # honest and keeps `-m non_rag_mariadb` and NON_RAG_MARIADB_REQUIRED from
    # quietly excluding it.
    marker = pytest.mark.__getattr__(MARIADB_MARKER)
    for item in items:
        if item.get_closest_marker(MARIADB_MARKER) is None and (
            MARIADB_HARNESS_FIXTURES & set(getattr(item, "fixturenames", ()))
        ):
            item.add_marker(marker)

    marked = [item for item in items if item.get_closest_marker(MARIADB_MARKER) is not None]
    if not marked:
        return

    unbacked = [
        item.nodeid
        for item in marked
        if not (MARIADB_HARNESS_FIXTURES & set(getattr(item, "fixturenames", ())))
    ]
    if unbacked:
        raise pytest.UsageError(
            f"these tests are marked {MARIADB_MARKER} but request none of "
            f"{sorted(MARIADB_HARNESS_FIXTURES)}, so they would assert against no "
            "database and still pass: " + ", ".join(sorted(unbacked))
        )

    if not _configured_mariadb_config(config) and environ.get(
        MARIADB_REQUIRED_ENV, ""
    ).strip().lower() in {"1", "true", "yes"}:
        # Raised before the census is stashed, so the terminal summary cannot
        # claim a run that is about to be aborted.
        raise pytest.UsageError(
            f"{MARIADB_REQUIRED_ENV} is set and {len(marked)} {MARIADB_MARKER} tests were "
            "selected, but no disposable MariaDB schema is configured; refusing to "
            "report a run that skipped them"
        )
    config.stash[_MARIADB_SELECTED] = len(marked)
    if _configured_mariadb_config(config):
        return
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in marked:
        item.add_marker(skip)
    config.stash[_MARIADB_SKIPPED] = len(marked)


def pytest_terminal_summary(terminalreporter, exitstatus, config: pytest.Config) -> None:
    """State the MariaDB census, so a skipped set is never read as a pass."""

    selected = config.stash.get(_MARIADB_SELECTED, 0)
    if not selected:
        return
    skipped = config.stash.get(_MARIADB_SKIPPED, 0)
    if skipped:
        terminalreporter.write_sep(
            "!", f"{skipped} of {selected} {MARIADB_MARKER} tests DID NOT RUN (no schema configured)"
        )
    else:
        terminalreporter.write_sep(
            "-", f"{selected} {MARIADB_MARKER} tests ran against the configured disposable schema"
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

    configured = _configured_mariadb_config(request.config)
    if not configured:
        pytest.skip(_SKIP_REASON)
    return _synthetic_target_from_url(_load_private_config(configured))


@pytest.fixture
def _loopback_socket_allowance(synthetic_mariadb_target: SyntheticMariaDBTarget):
    """Permit TCP to the guarded disposable target for this one test only.

    `pytest.ini` runs the whole suite under `--disable-socket
    --allow-unix-socket`, which is why the MariaDB-marked tests could not in
    fact connect: `socket.socket` and `socket.getaddrinfo` are both blocked
    before a TCP driver reaches the database.  The allowance lives here, on
    the fixture that needs it, rather than in `addopts` -- where it would
    apply to every test in the suite -- and rather than on the marker, so a
    test that uses the harness without the marker is still able to connect.

    `enable_socket()` restores the real `socket`/`getaddrinfo`;
    `socket_allow_hosts` then re-blocks `connect()` for everything except the
    loopback forms and the dedicated disposable container name that
    `_synthetic_target_from_url` has already restricted the URL to.  Teardown
    puts the suite-wide block back, and pytest-socket's own per-test teardown
    is a second layer behind that.
    """

    from pytest_socket import disable_socket, enable_socket, socket_allow_hosts

    enable_socket()
    socket_allow_hosts(sorted(SYNTHETIC_MARIADB_HOSTS), allow_unix_socket=True)
    try:
        yield
    finally:
        disable_socket(allow_unix_socket=True)


@pytest.fixture
def synthetic_mariadb_engine(
    request: pytest.FixtureRequest,
    synthetic_mariadb_target: SyntheticMariaDBTarget,
    _loopback_socket_allowance: None,
):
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
                if table == "rag_library_nodes":
                    # This guarded disposable schema owns the complete tree.
                    # MariaDB checks self-FKs per row even in a bulk DELETE.
                    connection.execute(text("UPDATE rag_library_nodes SET parent_id = NULL"))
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
                    # A migration downgrade test intentionally removes the
                    # later library tables; teardown must remain idempotent.
                    if inspect(connection).has_table(table):
                        if table == "rag_library_nodes":
                            connection.execute(text("UPDATE rag_library_nodes SET parent_id = NULL"))
                        connection.execute(text(f"DELETE FROM {table}"))
    finally:
        try:
            if acquired:
                lock_connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name})
            lock_connection.rollback()
        finally:
            lock_connection.close()
