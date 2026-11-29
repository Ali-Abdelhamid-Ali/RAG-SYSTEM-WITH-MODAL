"""Explicit SQLAlchemy engine and session-factory construction."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import Engine, event, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from .config import DatabaseSettings
from scr.observability import SafeStageTimer, current_correlation_context
from scr.telemetry.sqlalchemy_metrics import install_job_metrics
from scr.operational_metrics import metrics_active, observe_job_transition


_QUERY_TIMERS = "_rag_safe_sql_query_timers"
_TRANSACTION_TIMER = "_rag_safe_sql_transaction_timer"


class ObservedQueuePool(QueuePool):
    """Time every public pool acquisition without inspecting queue internals.

    This is an acquisition/connection-pre-ping duration, not a claim about
    time spent waiting in QueuePool's internal queue.  It applies uniformly to
    repository sessions and the acceptance coordinator.
    """

    def connect(self):
        timer: SafeStageTimer | None = None
        try:
            timer = SafeStageTimer.begin("sql_connection_acquire")
        except Exception:
            timer = None
        try:
            connection = super().connect()
        except BaseException as error:
            _end_timer(timer, error=error)
            raise
        _end_timer(timer)
        return connection


def _sql_operation(context: Any) -> str:
    """Classify a compiled operation without retaining its SQL or binds."""

    if getattr(context, "isinsert", False):
        return "insert"
    if getattr(context, "isupdate", False):
        return "update"
    if getattr(context, "isdelete", False):
        return "delete"
    if getattr(context, "isddl", False):
        return "ddl"
    statement = getattr(getattr(context, "compiled", None), "statement", None)
    if getattr(statement, "is_select", False):
        return "select"
    return "other"


_OWN_TABLE_PREFIX = "rag_"
_SQL_TABLE = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+`?([A-Za-z_][A-Za-z0-9_]{0,55})`?", re.IGNORECASE)


def sql_statement_name(operation: str | None, statement: Any) -> str:
    """A stable, text-free name for a statement: its operation and first table.

    Plan 2026-11-10 (phase 1): a slow query line said only ``select``.  The
    table name is a schema identifier from our own code, never a bound value
    (parameters stay hidden); anything that does not look like one is dropped.
    """

    op = operation if isinstance(operation, str) and operation.isalpha() else "other"
    match = _SQL_TABLE.search(statement) if isinstance(statement, str) else None
    table = match.group(1).lower() if match else ""
    # Only our own schema's tables are named; any other identifier is dropped.
    return f"{op}_{table}" if table.startswith(_OWN_TABLE_PREFIX) else op


def _end_timer(timer: SafeStageTimer | None, *, error: BaseException | None = None, cancelled: bool = False) -> None:
    """End best-effort telemetry without allowing it to affect SQL work."""

    if timer is None:
        return
    try:
        if error is not None:
            timer.fail(error)
        elif cancelled:
            timer.end(outcome="cancelled")
        else:
            timer.end()
    except Exception:
        return


def install_sql_observability(engine: Engine) -> Engine:
    """Attach bounded SQL timing hooks with no SQL, bind, DSN, or error text.

    The handlers only retain ``SafeStageTimer`` instances on each connection.
    They classify compiled operation kinds, never fingerprint or serialize a
    statement, and intentionally swallow telemetry failures.
    """

    # Small unit seams can replace ``create_engine`` with an opaque sentinel
    # solely to inspect arguments.  Real SQLAlchemy engines are instrumented;
    # never require a test double to emulate an Engine internals surface.
    if not isinstance(engine, Engine):
        return engine
    if getattr(engine, "_rag_safe_sql_observability", False):
        return engine
    setattr(engine, "_rag_safe_sql_observability", True)

    @event.listens_for(engine, "before_cursor_execute")
    def _before_cursor_execute(connection, _cursor, _statement, _parameters, context, _executemany) -> None:
        try:
            operation = _sql_operation(context)
            name = sql_statement_name(operation, _statement)
            timer = SafeStageTimer.begin("sql_query", sql_operation=operation, sql_name=name)
            connection.info.setdefault(_QUERY_TIMERS, []).append((timer, operation, name))
        except Exception:
            return

    @event.listens_for(engine, "after_cursor_execute")
    def _after_cursor_execute(connection, _cursor, _statement, _parameters, _context, _executemany) -> None:
        try:
            timers = connection.info.get(_QUERY_TIMERS)
            item = timers.pop() if isinstance(timers, list) and timers else None
            timer, operation, name = item if isinstance(item, tuple) else (None, None, None)
            if timer is not None:
                timer.end(sql_operation=operation, sql_name=name)
        except Exception:
            return

    @event.listens_for(engine, "handle_error")
    def _handle_error(context) -> None:
        try:
            connection = getattr(context, "connection", None)
            timers = getattr(connection, "info", {}).get(_QUERY_TIMERS) if connection is not None else None
            item = timers.pop() if isinstance(timers, list) and timers else None
            timer, operation, name = item if isinstance(item, tuple) else (None, None, None)
            if timer is not None:
                timer.fail(getattr(context, "original_exception", None), sql_operation=operation, sql_name=name)
        except Exception:
            return

    @event.listens_for(engine, "begin")
    def _begin(connection) -> None:
        try:
            previous = connection.info.pop(_TRANSACTION_TIMER, None)
            _end_timer(previous, cancelled=True)
            connection.info[_TRANSACTION_TIMER] = SafeStageTimer.begin("sql_transaction_scope")
        except Exception:
            return

    @event.listens_for(engine, "commit")
    def _commit(connection) -> None:
        try:
            # SQLAlchemy dispatches this just before the DBAPI commit.  The
            # metric is therefore transaction scope through commit entry, not
            # an assertion that the driver commit has already succeeded.
            timer = connection.info.pop(_TRANSACTION_TIMER, None)
            if timer is not None:
                timer.end(sql_boundary="commit_enter")
        except Exception:
            return

    @event.listens_for(engine, "rollback")
    def _rollback(connection) -> None:
        try:
            timer = connection.info.pop(_TRANSACTION_TIMER, None)
            if timer is not None:
                timer.end(outcome="cancelled", sql_boundary="rollback_enter")
        except Exception:
            return

    return engine


def create_database_engine(settings: DatabaseSettings) -> Engine:
    """Build a bounded MariaDB engine without exposing bind parameters in logs."""

    settings.validate()
    engine = create_engine(
        settings.database_url,
        connect_args={"connect_timeout": settings.connect_timeout, "read_timeout": settings.read_timeout, "write_timeout": settings.write_timeout},
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout,
        pool_recycle=settings.pool_recycle,
        poolclass=ObservedQueuePool,
        pool_pre_ping=True,
        hide_parameters=True,
        # Each repository transaction is short and may retry a deterministic
        # Raven event.  READ COMMITTED avoids InnoDB's stale snapshot/write
        # conflict (error 1020) after another request inserts that same UUID.
        isolation_level="READ COMMITTED",
    )
    return install_sql_observability(engine)


def create_session_factory(
    settings: DatabaseSettings | None = None,
) -> sessionmaker[Session]:
    """Return a factory; no network connection opens until a session is used."""

    active = settings or DatabaseSettings.from_environment()
    factory = sessionmaker(
        bind=create_database_engine(active),
        autoflush=False,
        expire_on_commit=False,
    )
    install_job_metrics(factory, current_correlation_context, enabled=metrics_active, observe=observe_job_transition)
    return factory
