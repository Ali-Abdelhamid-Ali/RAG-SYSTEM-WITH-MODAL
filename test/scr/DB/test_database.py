"""Mirrors engine/session helpers in `scr/DB/database.py`."""
from __future__ import annotations

import sqlite3

from sqlalchemy import create_engine, select, text

from scr.DB.config import DatabaseSettings
from scr.DB.database import (
    create_database_engine,
    create_session_factory,
    get_db,
    install_sql_observability,
    ObservedQueuePool,
)


def test_engine_factory_builds_a_hidden_parameter_mariadb_engine_without_connecting() -> None:
    settings = DatabaseSettings(
        "mysql+pymysql://student:secret@127.0.0.1/rag_nonrag_test_engine",
        pool_size=2,
        max_overflow=3,
        pool_timeout=4,
        pool_recycle=5,
    )
    engine = create_database_engine(settings)
    try:
        assert engine.url.database == "rag_nonrag_test_engine"
        assert engine.hide_parameters is True
        assert engine.pool._pre_ping is True
        assert engine.pool.size() == 2
        assert engine.pool._max_overflow == 3
        assert engine.pool._timeout == 4
        assert engine.pool._recycle == 5
        assert engine.dialect.get_isolation_level is not None
    finally:
        engine.dispose()


def test_session_factory_is_lazy_and_get_db_closes_the_callers_session() -> None:
    settings = DatabaseSettings("mysql+pymysql://student:secret@127.0.0.1/rag_nonrag_test_session")
    factory = create_session_factory(settings)
    session = factory()
    assert session.bind is not None
    session.close()

    class ClosedSession:
        closed = False
        def close(self) -> None:
            self.closed = True

    captured = ClosedSession()
    generator = get_db(lambda: captured)  # type: ignore[arg-type]
    assert next(generator) is captured
    try:
        next(generator)
    except StopIteration:
        pass
    assert captured.closed is True


def test_session_factory_uses_read_committed_without_opening_a_connection(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_engine(*_args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("scr.DB.database.create_engine", fake_engine)
    factory = create_session_factory(
        DatabaseSettings("mysql+pymysql://student:secret@127.0.0.1/rag_nonrag_test_session_options")
    )

    assert factory.kw["autoflush"] is False
    assert factory.kw["expire_on_commit"] is False
    assert captured["isolation_level"] == "READ COMMITTED"


def test_get_db_closes_the_session_when_the_caller_raises() -> None:
    class ClosedSession:
        closed = False
        def close(self) -> None:
            self.closed = True

    captured = ClosedSession()
    generator = get_db(lambda: captured)  # type: ignore[arg-type]
    next(generator)
    try:
        generator.throw(RuntimeError("caller failed"))
    except RuntimeError:
        pass
    assert captured.closed is True


def test_sql_engine_instrumentation_classifies_operations_without_recording_sql_or_binds(monkeypatch) -> None:
    """The engine emits only fixed operation classes and terminal timings."""

    import scr.DB.database as database

    records: list[tuple[str, str, dict[str, object]]] = []

    class Timer:
        def __init__(self, stage: str) -> None:
            self.stage = stage

        @classmethod
        def begin(cls, stage: str, **fields):
            records.append(("begin", stage, dict(fields)))
            return cls(stage)

        def end(self, **fields) -> None:
            records.append(("end", self.stage, dict(fields)))

        def fail(self, _error=None, **fields) -> None:
            records.append(("failure", self.stage, dict(fields)))

    monkeypatch.setattr(database, "SafeStageTimer", Timer)
    engine = install_sql_observability(create_engine("sqlite://"))
    try:
        with engine.begin() as connection:
            assert connection.execute(select(1)).scalar_one() == 1
        with engine.connect() as connection:
            try:
                connection.execute(text("SELECT * FROM missing_observability_table"))
            except Exception:
                pass
    finally:
        engine.dispose()

    query_records = [fields for _kind, stage, fields in records if stage == "sql_query"]
    assert {fields.get("sql_operation") for fields in query_records} >= {"select"}
    assert all(
        "missing_observability_table" not in repr(fields) and "SELECT" not in repr(fields)
        for _kind, _stage, fields in records
    )
    assert any(kind == "failure" and stage == "sql_query" for kind, stage, _fields in records)
    assert any(
        kind == "end" and stage == "sql_transaction_scope" and fields.get("sql_boundary") == "commit_enter"
        for kind, stage, fields in records
    )


def test_every_queue_pool_acquisition_is_timed_without_claiming_internal_wait(monkeypatch) -> None:
    """The public QueuePool connect boundary covers all repository sessions."""

    import scr.DB.database as database

    records: list[tuple[str, str]] = []

    class Timer:
        @classmethod
        def begin(cls, stage: str, **_fields):
            records.append(("begin", stage))
            return cls()

        def end(self, **_fields) -> None:
            records.append(("end", "sql_connection_acquire"))

        def fail(self, _error=None, **_fields) -> None:
            records.append(("failure", "sql_connection_acquire"))

    monkeypatch.setattr(database, "SafeStageTimer", Timer)
    pool = ObservedQueuePool(lambda: sqlite3.connect(":memory:"), pool_size=1, max_overflow=0)
    try:
        connection = pool.connect()
        connection.close()
    finally:
        pool.dispose()
    assert records == [("begin", "sql_connection_acquire"), ("end", "sql_connection_acquire")]
