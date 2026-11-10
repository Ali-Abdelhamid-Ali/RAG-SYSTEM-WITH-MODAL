"""``alembic/env.py`` must configure logging without silencing the application.

``logging.config.fileConfig`` defaults ``disable_existing_loggers`` to True.
``alembic.ini`` names only ``root``, ``sqlalchemy`` and ``alembic``, so that
default sets ``disabled = True`` on *every* logger this project had already
created in the interpreter -- ``rag.identity.retirement`` among them.  A
disabled logger raises nothing and returns nothing, so the identity-retirement
audit record simply stopped existing after any migration run in the same
process.  That record is the whole point of the retirement mechanism: it
replaced fourteen foreign keys into the ERP-owned ``tabUser`` whose
``ON DELETE CASCADE`` removed our rows with no record and no code to point at.

Nothing here opens a socket or a database connection.  The migration run is a
real one: Alembic's offline (``--sql``) mode drives ``env.py`` end to end in
this interpreter and renders DDL without connecting, which is exactly the
code path whose module-level ``fileConfig`` call is under test.
"""

from __future__ import annotations

import ast
import contextlib
import io
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scr.DB.config import DatabaseSettings
from scr.stores.access.identity_retirement import (
    RetirementConfirmation,
    apply_confirmed_identity_retirement,
)
from scr.stores.access.identity_retirement import logger as retirement_logger


ROOT = Path(__file__).resolve().parents[2]
ENV_PY = ROOT / "alembic" / "env.py"

# The last revision in the chain renders offline; several earlier ones
# introspect the live schema and cannot, which is a property of those applied
# revisions and not of ``env.py``.  Logging is configured when ``env.py`` is
# imported, before any revision runs, so one renderable step is a complete
# exercise of the behaviour under test.
_OFFLINE_RANGE = "20261013_library_utc_default:head"

# Every logger this project creates by an explicit name.  ``alembic.ini``
# configures none of them, so the ``fileConfig`` default disabled all of them
# together -- a fix that rescued only the retirement logger would be half a
# fix, and the single keyword rescues the whole set.
#
# Pinned to the source by ``test_project_loggers_are_exactly_the_named_loggers_in_scr``.
# A name nothing creates is not harmless here: ``logging.getLogger`` makes it
# on demand, *after* ``fileConfig`` ran, so its ``disabled is False`` check
# passes on a logger that was never at risk.  Four such names
# (``rag.model_telemetry``, ``rag.retrieval_telemetry``,
# ``raven.local_chat_orchestration``, ``raven.local_dev_chat``) outlived their
# modules here until 2026-10-06.
PROJECT_LOGGERS = (
    "rag.gpu_metrics",
    "langsmith.client",
    "raven.student_feedback",
    "rag.api",
    "rag.identity.retirement",
    "rag.library.api",
    "rag.metrics",
    "raven.chat_service",
    "raven.job_service",
    # First-question fixes (2026-10-11): the gateway readiness probe / warmer.
    "raven.model_gateway_readiness",
    # WS2 (2026-10-29): the Raven REST inbox, its delivery and identity reads.
    "rag.raven.inbox",
    "rag.raven.delivery",
    "rag.raven.frappe_rest",
    # WS3 (2026-10-29): the mobile assistant API's startup wiring.
    "rag.assistant.mobile",
    # review-fix-a (2026-11-01): the REST LMS change poller and its worker wiring.
    "rag.raven.lms_changes",
    # 2026-11-04: the library worker waiting for a cold GPU.
    "raven.library.model_wait",
    "rag.library.lms_sync",
    # Release 2026-11-08 (C2): the optional failed-sync alert.
    "raven.library.lms_alert",
    # Release 2026-11-08 (B4): the library worker's failure-code log.
    "raven.library.worker",
    "modal_gateway",
    "uvicorn.access",
    "uvicorn.error",
)

_REFERENCE = "ticket-2026-0049"
_RETIRED = "retired-student@example.invalid"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _file_config_keywords() -> dict[str, object]:
    """The keywords ``env.py`` actually passes to ``fileConfig``, from source."""

    tree = ast.parse(ENV_PY.read_text(encoding="utf-8"), filename=str(ENV_PY))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "fileConfig"
        ):
            return {
                keyword.arg: ast.literal_eval(keyword.value)
                for keyword in node.keywords
                if keyword.arg is not None
            }
    raise AssertionError("alembic/env.py no longer calls fileConfig")


def _literal_logger_names_in_scr() -> set[str]:
    """Every ``getLogger("<literal>")`` call under ``scr/``, at any depth."""

    names: set[str] = set()
    for path in sorted((ROOT / "scr").rglob("*.py")):
        if "__pycache__" in path.parts or "build" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or len(node.args) != 1:
                continue
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            argument = node.args[0]
            if called == "getLogger" and isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                names.add(argument.value)
    return names


def test_project_loggers_are_exactly_the_named_loggers_in_scr() -> None:
    """A stale name would make the survival check below vacuous; a missing one unguarded."""

    found = _literal_logger_names_in_scr()
    assert found, "the scan matched no getLogger call; it has gone vacuous"
    assert set(PROJECT_LOGGERS) == found
    assert len(PROJECT_LOGGERS) == len(set(PROJECT_LOGGERS))


def test_env_configures_logging_without_disabling_existing_loggers() -> None:
    """Pin the keyword itself, so the silent default cannot return quietly."""

    assert _file_config_keywords().get("disable_existing_loggers") is False


def test_identity_retirement_audit_record_survives_a_migration_run_in_one_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run a migration in this interpreter, then prove the audit record lands."""

    # Offline mode never connects; the URL is read only to select a dialect.
    monkeypatch.setattr(
        DatabaseSettings,
        "from_environment",
        classmethod(lambda cls, *args, **kwargs: DatabaseSettings(
            "mysql+pymysql://synthetic:synthetic@127.0.0.1:3306/synthetic"
        )),
    )
    capture = _Capture()
    retirement_logger.addHandler(capture)
    monkeypatch.setattr(retirement_logger, "level", logging.INFO, raising=False)
    try:
        from alembic import command
        from alembic.config import Config

        config = Config(str(ROOT / "alembic.ini"))
        rendered = io.StringIO()
        with contextlib.redirect_stdout(rendered):
            command.upgrade(config, _OFFLINE_RANGE, sql=True)
        # The run really happened: DDL was rendered for the step.
        assert rendered.getvalue().strip()

        # No logger the application created may have been switched off.
        for name in PROJECT_LOGGERS:
            assert logging.getLogger(name).disabled is False, name

        # Drive the real audit statement.  The purge itself is another
        # module's contract and needs a database; this test is about whether
        # the record that purge produces can still be written at all.
        monkeypatch.setattr(
            "scr.stores.access.identity_retirement.purge_retired_identity",
            lambda _session, _user_id: {"rag_chat_jobs.owner_user_id": 2, "retained.rag_library_resources.created_by_user_id": 1},
        )
        report = apply_confirmed_identity_retirement(
            session_factory=lambda: contextlib.nullcontext(
                type("_Session", (), {"commit": lambda self: None})()
            ),
            confirmation=RetirementConfirmation(
                user_id=_RETIRED,
                confirmation_reference=_REFERENCE,
                confirmed_at=datetime.now(UTC),
            ),
        )
    finally:
        retirement_logger.removeHandler(capture)

    assert report == {"rag_chat_jobs.owner_user_id": 2, "retained.rag_library_resources.created_by_user_id": 1}
    assert len(capture.messages) == 1
    applied = capture.messages[0]
    assert applied.startswith("identity_retirement_applied ")
    # The subject is the opaque confirmation reference and nothing else: the
    # retired identity must never reach a log line.
    assert f"confirmation={_REFERENCE}" in applied
    assert _RETIRED not in applied
    assert "@" not in applied


def test_the_file_config_default_would_silence_every_project_logger() -> None:
    """Show the failure this keyword prevents, in a throwaway interpreter.

    ``fileConfig`` mutates process-global logging state, and proving the
    negative here would silence the loggers of every test that runs after this
    one.  A subprocess keeps the demonstration honest and contained.  It runs
    with no network and no database: it only configures logging.
    """

    script = (
        "import logging, logging.config, sys\n"
        f"names = {PROJECT_LOGGERS!r}\n"
        "for name in names:\n"
        "    logging.getLogger(name).setLevel(logging.INFO)\n"
        f"logging.config.fileConfig({str(ROOT / 'alembic.ini')!r})\n"
        "disabled = [n for n in names if logging.getLogger(n).disabled]\n"
        "sys.stdout.write(repr(sorted(disabled)))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120, cwd=str(ROOT)
    )
    assert completed.returncode == 0, completed.stderr
    # Not just the retirement logger: the default took the whole set.
    assert sorted(ast.literal_eval(completed.stdout)) == sorted(PROJECT_LOGGERS)
