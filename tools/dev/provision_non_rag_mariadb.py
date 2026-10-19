"""Provision and dispose the throwaway MariaDB schema the test suite uses.

WHY THIS EXISTS
---------------
``pytest.ini`` has declared the ``non_rag_mariadb`` marker, and
``test/conftest.py`` has enforced a private mode-0600 config, a
``rag_nonrag_test_`` schema prefix, a loopback-only host, a sentinel row and
an advisory lock, since before this script.  What was missing was the step
that *creates* that schema.  Every operator had to reconstruct it from the
guard code, which is why the MariaDB-backed tests were effectively never run
and why the suite drifted onto SQLite.

WHAT IT GUARANTEES
------------------
* Its own container.  The schema lives in a container named
  ``rag-nonrag-mariadb`` that this script creates and destroys.  It is not the
  isolated Raven stack's ``raven-isolated-mariadb-1``, it has no named volume,
  and ``down`` removes it entirely.  Nothing but this schema can be reached
  from it because nothing else is in it.
* Its own schema, dropped and recreated on every ``up``, so no test ever sees
  another run's rows.  Every DDL statement is prefix-checked before it is
  sent; this script cannot name a schema outside ``rag_nonrag_test_``.
* It refuses to run if the resulting URL equals ``DATABASE_URL``, the same
  refusal ``test/conftest.py`` makes, so a developer with a real database
  configured cannot point the destructive fixture at it.
* The same digest-pinned MariaDB image the local deployment runs, read out of
  ``infrastructure/raven_isolated/compose.yml``.  Testing against a different
  server version would reintroduce exactly the fidelity gap this closes.

It never reads the project ``.env``, never connects anywhere but
``127.0.0.1``, and never contacts the university's server or database.

USAGE
-----
    python tools/dev/provision_non_rag_mariadb.py up
    eval "$(python tools/dev/provision_non_rag_mariadb.py env)"
    .venv/bin/python -m pytest test/scr/stores/library -q
    python tools/dev/provision_non_rag_mariadb.py down

``up`` needs network only the first time, to pull the pinned image.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infrastructure/raven_isolated/compose.yml"
CONFIG_PATH = ROOT / "test/.non_rag_mariadb.json"

# Mirrors test/conftest.py.  Those are the authority; these must agree.
SCHEMA_PREFIX = "rag_nonrag_test_"
SENTINEL_TABLE = "rag_nonrag_test_sentinel"
CONFIRMATION = "synthetic-only"

# A dedicated name.  `raven-isolated-mariadb-1` is the local deployment's
# database and is never touched by this script.
CONTAINER = "rag-nonrag-mariadb"
DEFAULT_SCHEMA = "rag_nonrag_test_local"
DEFAULT_PORT = 13306
# The datadir lives on a tmpfs, so the schema cannot outlive the container
# even if `down` is never run.
DATADIR_TMPFS = "/var/lib/mysql:rw,size=1536m"


class ProvisionError(RuntimeError):
    """A guard refused; nothing was created or destroyed."""


def _pinned_mariadb_image() -> str:
    """Read the digest-pinned image the local MariaDB deployment uses."""

    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(r"^\s*image:\s*(mariadb@sha256:[0-9a-f]{64})\s*$", text, re.MULTILINE)
    if match is None:
        raise ProvisionError(
            f"{COMPOSE} does not pin a mariadb image by digest; refusing to guess one"
        )
    return match.group(1)


def _check_schema_name(schema: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]+", schema or ""):
        raise ProvisionError("schema name must be alphanumeric/underscore only")
    if not schema.startswith(SCHEMA_PREFIX):
        raise ProvisionError(f"schema name must start with {SCHEMA_PREFIX!r}")
    return schema


def _docker(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        check=check,
        text=True,
        capture_output=capture,
    )


def _container_state() -> str | None:
    result = _docker(
        "ps", "-a", "--filter", f"name=^{CONTAINER}$", "--format", "{{.State}}", check=False
    )
    state = (result.stdout or "").strip().splitlines()
    return state[0] if state else None


def _url(*, password: str, port: int, schema: str) -> str:
    return f"mysql+pymysql://root:{password}@127.0.0.1:{port}/{schema}"


def _load_config() -> dict | None:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_config(payload: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Create at 0600 before any byte is written, so the credential is never
    # briefly world-readable.
    descriptor = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod(CONFIG_PATH, 0o600)


def _connect(url: str, *, database: str | None):
    import sqlalchemy

    target = url if database is not None else url.rsplit("/", 1)[0] + "/"
    return sqlalchemy.create_engine(target, hide_parameters=True, pool_pre_ping=False)


def _wait_ready(url: str, *, timeout: float) -> None:
    from sqlalchemy import text

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        engine = _connect(url, database=None)
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return
        except Exception as error:  # noqa: BLE001 - retried until the deadline
            last = error
            time.sleep(1.0)
        finally:
            engine.dispose()
    raise ProvisionError(f"disposable MariaDB did not become reachable within {timeout:.0f}s: {last}")


def _create_schema(url: str, schema: str) -> None:
    from sqlalchemy import text

    _check_schema_name(schema)
    engine = _connect(url, database=None)
    try:
        with engine.begin() as connection:
            # Prefix-guarded above; this is the one and only schema this
            # script will ever drop.
            connection.execute(text(f"DROP DATABASE IF EXISTS `{schema}`"))
            connection.execute(
                text(
                    f"CREATE DATABASE `{schema}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )
    finally:
        engine.dispose()

    engine = _connect(url, database=schema)
    try:
        with engine.begin() as connection:
            # The sentinel test/conftest.py requires before it will open a
            # connection, let alone migrate or delete anything.
            connection.execute(
                text(
                    f"CREATE TABLE `{SENTINEL_TABLE}` ("
                    "id INT NOT NULL PRIMARY KEY, "
                    "purpose VARCHAR(32) NOT NULL"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
                )
            )
            connection.execute(
                text(f"INSERT INTO `{SENTINEL_TABLE}` (id, purpose) VALUES (1, :purpose)"),
                {"purpose": CONFIRMATION},
            )
            # ERP-owned table, not ours to migrate: Alembic only references
            # `tabUser.name` as an FK target and scr/DB/external_user.py
            # validates it is exactly Frappe's varchar(140) utf8mb4_unicode_ci.
            # Create it with that contract or every migration fails closed.
            connection.execute(
                text(
                    "CREATE TABLE `tabUser` ("
                    "name VARCHAR(140) COLLATE utf8mb4_unicode_ci NOT NULL PRIMARY KEY"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
                )
            )
    finally:
        engine.dispose()


def _drop_schema(url: str, schema: str) -> None:
    from sqlalchemy import text

    _check_schema_name(schema)
    engine = _connect(url, database=None)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{schema}`"))
    finally:
        engine.dispose()


def command_up(args: argparse.Namespace) -> int:
    schema = _check_schema_name(args.schema)
    if args.no_container:
        # CI path: the server is already running (a GitHub Actions service
        # container, for example).  Only the schema, the sentinel and the
        # credential file are created, through exactly the same code as the
        # local path, so what CI tests against cannot drift from what a
        # developer tests against.
        password = os.environ.get(args.password_env, "")
        if not password:
            raise ProvisionError(f"{args.password_env} is empty; refusing to guess a password")
        url = _url(password=password, port=args.port, schema=schema)
        if url == os.environ.get("DATABASE_URL"):
            raise ProvisionError("refusing: the disposable URL equals the process DATABASE_URL")
        _wait_ready(url, timeout=args.timeout)
        _create_schema(url, schema)
        _write_config(
            {
                "url": url,
                "container": None,
                "database": schema,
                "password": password,
                "port": args.port,
                "purpose": CONFIRMATION,
            }
        )
        print(f"schema {schema} created on the existing 127.0.0.1:{args.port} server", file=sys.stderr)
        return 0

    image = _pinned_mariadb_image()
    existing = _load_config()
    state = _container_state()

    if state is not None and existing and existing.get("container") == CONTAINER:
        password = existing["password"]
        port = int(existing["port"])
        if state != "running":
            _docker("start", CONTAINER)
    else:
        if state is not None:
            # Unknown credentials for a container we cannot authenticate to.
            # It holds nothing but a previous run's throwaway schema.
            print(f"removing the previous disposable container {CONTAINER}", file=sys.stderr)
            _docker("rm", "-f", CONTAINER)
        password = secrets.token_urlsafe(24)
        port = args.port
        print(f"starting {CONTAINER} on 127.0.0.1:{port} from {image}", file=sys.stderr)
        _docker(
            "run",
            "--detach",
            "--name",
            CONTAINER,
            # Loopback only. test/conftest.py refuses any other host anyway.
            "--publish",
            f"127.0.0.1:{port}:3306",
            "--tmpfs",
            DATADIR_TMPFS,
            "--env",
            f"MARIADB_ROOT_PASSWORD={password}",
            image,
            "--character-set-server=utf8mb4",
            "--collation-server=utf8mb4_unicode_ci",
            "--skip-character-set-client-handshake",
        )

    url = _url(password=password, port=port, schema=schema)
    if url == os.environ.get("DATABASE_URL"):
        raise ProvisionError("refusing: the disposable URL equals the process DATABASE_URL")

    _wait_ready(url, timeout=args.timeout)
    _create_schema(url, schema)
    _write_config(
        {
            "url": url,
            "container": CONTAINER,
            "database": schema,
            "password": password,
            "port": port,
            "purpose": CONFIRMATION,
        }
    )
    print(f"schema {schema} created; credential written to {CONFIG_PATH} (mode 0600)", file=sys.stderr)
    print(f"next: eval \"$({sys.executable} {Path(__file__).relative_to(ROOT)} env)\"", file=sys.stderr)
    return 0


def command_down(_args: argparse.Namespace) -> int:
    existing = _load_config()
    owns_container = bool(existing) and existing.get("container") == CONTAINER
    if existing:
        schema = _check_schema_name(existing.get("database", ""))
        try:
            _drop_schema(existing["url"], schema)
            print(f"dropped schema {schema}", file=sys.stderr)
        except Exception as error:  # noqa: BLE001 - removal below is authoritative
            print(f"schema drop skipped: {error}", file=sys.stderr)
    # Only remove a container this tool started.  With `up --no-container` the
    # server belongs to CI (or to the operator) and is not ours to destroy.
    if owns_container and _container_state() is not None:
        _docker("rm", "-f", CONTAINER)
        print(f"removed container {CONTAINER}", file=sys.stderr)
    if CONFIG_PATH.exists():
        CONFIG_PATH.unlink()
        print(f"removed {CONFIG_PATH}", file=sys.stderr)
    return 0


def command_env(_args: argparse.Namespace) -> int:
    existing = _load_config()
    if not existing:
        raise ProvisionError(f"{CONFIG_PATH} is absent; run `up` first")
    # Never print the URL or the password: only the two pointers the test
    # harness needs.  conftest.py reads the credential from the 0600 file.
    #
    # Every value is shell-quoted.  This output exists to be `eval`ed, and the
    # repository's own checkout path contains an apostrophe (`ali's file`), so
    # an unquoted path broke the documented `eval "$(... env)"` outright.
    # shlex.quote is POSIX single-quoting, correct for any character a path
    # can hold: spaces, `'`, `"`, `$`, backticks, newlines.
    print(f"export NON_RAG_MARIADB_CONFIG={shlex.quote(str(CONFIG_PATH))}")
    print(f"export NON_RAG_MARIADB_CONFIRM={shlex.quote(CONFIRMATION)}")
    return 0


def command_status(_args: argparse.Namespace) -> int:
    existing = _load_config()
    state = _container_state() or "absent"
    print(f"container {CONTAINER}: {state}")
    print(f"config {CONFIG_PATH}: {'present' if existing else 'absent'}")
    if existing:
        print(f"schema: {existing.get('database')}")
    configured = os.environ.get("NON_RAG_MARIADB_CONFIG") or ""
    confirmed = os.environ.get("NON_RAG_MARIADB_CONFIRM") or ""
    print(f"NON_RAG_MARIADB_CONFIG: {'set' if configured else 'unset'}")
    print(f"NON_RAG_MARIADB_CONFIRM: {'set' if confirmed == CONFIRMATION else 'unset or wrong'}")
    return 0 if existing and state == "running" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("up", help="start the disposable container and create a fresh schema")
    up.add_argument("--schema", default=DEFAULT_SCHEMA)
    up.add_argument("--port", type=int, default=DEFAULT_PORT)
    up.add_argument("--timeout", type=float, default=120.0)
    up.add_argument(
        "--no-container",
        action="store_true",
        help="Use an already-running loopback server (CI service container) instead of starting one.",
    )
    up.add_argument(
        "--password-env",
        default="MARIADB_ROOT_PASSWORD",
        help="With --no-container: the environment variable holding the root password.",
    )
    up.set_defaults(handler=command_up)

    down = sub.add_parser("down", help="drop the schema, remove the container and the credential")
    down.set_defaults(handler=command_down)

    env = sub.add_parser("env", help="print the two exports pytest needs")
    env.set_defaults(handler=command_env)

    status = sub.add_parser("status", help="report whether the disposable target is available")
    status.set_defaults(handler=command_status)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ProvisionError as error:
        print(f"non-rag-mariadb: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        print(f"non-rag-mariadb: docker failed: {error.stderr or error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
