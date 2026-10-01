"""Mirrors engine/session helpers in `scr/DB/database.py`."""
from __future__ import annotations

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_database_engine, create_session_factory, get_db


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
