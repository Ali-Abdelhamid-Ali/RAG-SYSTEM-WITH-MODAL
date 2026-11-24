"""Plan 2026-11-23, Part 3 (أ): a pin scope reuses one connection; every session keeps its own transaction.

Runs on the disposable MariaDB: commit visibility from a second connection is
the property that matters, and SQLite would not show it.
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import anyio
import pytest
from sqlalchemy import event, text

from scr.DB.config import DatabaseSettings
from scr.DB.connection_pin import ConnectionPinSettings, PinnableSessionFactory, pin_scope_active
from scr.DB.database import create_session_factory


_TABLE = "rag_test_connection_pin"


@pytest.fixture
def world(synthetic_mariadb_engine, synthetic_mariadb_target):
    with synthetic_mariadb_engine.begin() as connection:
        connection.execute(text(f"CREATE TABLE IF NOT EXISTS {_TABLE} (k VARCHAR(64) PRIMARY KEY, v INT NOT NULL)"))
    plain = create_session_factory(DatabaseSettings(synthetic_mariadb_target.url, pool_size=4, max_overflow=0))
    engine = plain.kw["bind"]
    checkouts: list[int] = []
    event.listen(engine.pool, "checkout", lambda *_: checkouts.append(1))
    try:
        yield {
            "on": PinnableSessionFactory(plain, ConnectionPinSettings(enabled=True)),
            "off": PinnableSessionFactory(plain, ConnectionPinSettings(enabled=False)),
            "checkouts": checkouts,
            "observer": synthetic_mariadb_engine,
        }
    finally:
        engine.dispose()
        with synthetic_mariadb_engine.begin() as connection:
            connection.execute(text(f"DROP TABLE IF EXISTS {_TABLE}"))


def _write(factory, key: str, value: int) -> None:
    with factory() as session, session.begin():
        session.execute(text(f"INSERT INTO {_TABLE} (k, v) VALUES (:k, :v)"), {"k": key, "v": value})


def _read(factory, key: str):
    with factory() as session:
        return session.execute(text(f"SELECT v FROM {_TABLE} WHERE k = :k"), {"k": key}).scalar_one_or_none()


def _seen_by_another_connection(world, key: str):
    with world["observer"].connect() as connection:
        return connection.execute(text(f"SELECT v FROM {_TABLE} WHERE k = :k"), {"k": key}).scalar_one_or_none()


@pytest.mark.non_rag_mariadb
def test_a_scope_pays_one_checkout_for_many_sessions(world) -> None:
    key = uuid.uuid4().hex
    world["checkouts"].clear()
    with world["on"].pinned():
        assert pin_scope_active()
        for index in range(5):
            _write(world["on"], f"{key}-{index}", index)
            assert _read(world["on"], f"{key}-{index}") == index
    assert len(world["checkouts"]) == 1
    assert not pin_scope_active()


@pytest.mark.non_rag_mariadb
def test_off_every_session_checks_out_its_own_connection(world) -> None:
    key = uuid.uuid4().hex
    world["checkouts"].clear()
    with world["off"].pinned():
        assert not pin_scope_active()
        for index in range(3):
            _write(world["off"], f"{key}-{index}", index)
    assert len(world["checkouts"]) == 3


@pytest.mark.non_rag_mariadb
def test_every_commit_is_durable_before_the_scope_ends(world) -> None:
    key = uuid.uuid4().hex
    with world["on"].pinned():
        _write(world["on"], key, 7)
        assert _seen_by_another_connection(world, key) == 7, "a commit inside a scope is a real commit"
        _read(world["on"], key)  # a read-only session leaves no transaction behind
        _write(world["on"], key + "-b", 8)
        assert _seen_by_another_connection(world, key + "-b") == 8


@pytest.mark.non_rag_mariadb
def test_a_failed_session_rolls_back_and_the_next_one_gets_a_fresh_connection(world) -> None:
    key = uuid.uuid4().hex
    world["checkouts"].clear()
    with world["on"].pinned():
        with pytest.raises(RuntimeError):
            with world["on"]() as session, session.begin():
                session.execute(text(f"INSERT INTO {_TABLE} (k, v) VALUES (:k, 1)"), {"k": key})
                raise RuntimeError("boom")
        assert _seen_by_another_connection(world, key) is None
        _write(world["on"], key, 2)
    assert _seen_by_another_connection(world, key) == 2
    assert len(world["checkouts"]) == 2


@pytest.mark.non_rag_mariadb
def test_a_session_left_open_is_never_handed_a_transaction_in_progress(world) -> None:
    key = uuid.uuid4().hex
    with world["on"].pinned():
        leaked = world["on"]()
        leaked.execute(text(f"INSERT INTO {_TABLE} (k, v) VALUES (:k, 1)"), {"k": key})
        # The leaked session still holds the pinned connection: the next caller gets a pooled one.
        other = world["on"]()
        assert other.connection() is not leaked.connection()
        other.close()
        leaked.rollback()
        leaked.close()
        _write(world["on"], key, 3)
    assert _seen_by_another_connection(world, key) == 3


@pytest.mark.non_rag_mariadb
def test_concurrent_threads_never_share_the_pinned_connection(world) -> None:
    key = uuid.uuid4().hex
    inside = threading.Barrier(2)
    seen: list[object] = []

    def worker(index: int) -> None:
        with world["on"]() as session, session.begin():
            seen.append(session.connection().connection.dbapi_connection)
            inside.wait(timeout=5)
            session.execute(text(f"INSERT INTO {_TABLE} (k, v) VALUES (:k, :v)"), {"k": f"{key}-{index}", "v": index})

    with world["on"].pinned():
        import contextvars

        threads = [threading.Thread(target=contextvars.copy_context().run, args=(worker, i)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
    assert len({id(item) for item in seen}) == 2
    assert _seen_by_another_connection(world, f"{key}-0") == 0
    assert _seen_by_another_connection(world, f"{key}-1") == 1


@pytest.mark.non_rag_mariadb
def test_factory_arguments_always_get_the_plain_factory(world) -> None:
    with world["on"].pinned():
        session = world["on"](expire_on_commit=True)
        try:
            assert type(session).__name__ == "Session"
        finally:
            session.close()


@pytest.mark.non_rag_mariadb
def test_the_async_scope_reaches_worker_threads_and_returns_the_connection(world) -> None:
    key = uuid.uuid4().hex
    world["checkouts"].clear()

    async def stretch() -> None:
        async with world["on"].pinned_async():
            await anyio.to_thread.run_sync(_write, world["on"], key, 1)
            assert await anyio.to_thread.run_sync(_read, world["on"], key) == 1
            await anyio.to_thread.run_sync(_write, world["on"], key + "-b", 2)
        assert not pin_scope_active()

    asyncio.run(stretch())
    assert len(world["checkouts"]) == 1
    engine = world["on"].kw["bind"]
    assert engine.pool.checkedout() == 0, "the scope returned its connection"


def test_settings_parse_strictly() -> None:
    assert ConnectionPinSettings.from_environment({}).enabled is False
    assert ConnectionPinSettings.from_environment({"RAVEN_DB_CONNECTION_PIN_ENABLED": "TRUE"}).enabled is True
    with pytest.raises(ValueError):
        ConnectionPinSettings.from_environment({"RAVEN_DB_CONNECTION_PIN_ENABLED": "maybe"})
    with pytest.raises(ValueError):
        ConnectionPinSettings(enabled="yes")  # type: ignore[arg-type]
