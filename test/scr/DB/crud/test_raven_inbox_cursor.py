"""``SqlAlchemyInboxCursorStore``: one leased, forward-only cursor row (WS2).

The rules run on SQLite for speed; the MariaDB tests prove the same rules at
the migrated head, including two pollers racing for the lease (§5.2: MariaDB
is the target).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.crud.raven_inbox_cursor import InboxCursorSiteConflict, SqlAlchemyInboxCursorStore
from scr.DB.models.raven_inbox_cursor import RavenInboxCursor
from scr.integrations.frappe_rest.inbox import INBOX_CONSUMER, InboxCursor

T0 = datetime(2026, 10, 29, 9, 0, tzinfo=UTC)
SITE = "raven.localhost"


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def sqlite_factory():
    engine = sa.create_engine("sqlite://")
    RavenInboxCursor.__table__.create(engine)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def _claim(store, owner: str, initial: InboxCursor | None = None):
    return store.claim(consumer=INBOX_CONSUMER, site=SITE, owner=owner, lease_seconds=30,
                       initial=initial or InboxCursor(T0 - timedelta(minutes=5)))


def _rules(factory) -> None:
    clock = _Clock()
    store = SqlAlchemyInboxCursorStore(factory, now=clock)
    first = _claim(store, "a")
    assert first == InboxCursor(T0 - timedelta(minutes=5))
    # Another poller waits while the lease is live, whatever its initial cursor.
    assert _claim(store, "b", InboxCursor(T0)) is None
    later = InboxCursor(T0 + timedelta(seconds=1), "msg-2")
    assert store.advance(consumer=INBOX_CONSUMER, owner="a", cursor=later, lease_seconds=30)
    # Never backwards.
    assert store.advance(consumer=INBOX_CONSUMER, owner="a", cursor=InboxCursor(T0), lease_seconds=30)
    assert _claim(store, "a") == later
    # The lease expires: "b" takes it, and "a" can no longer advance.
    clock.now = T0 + timedelta(seconds=31)
    assert _claim(store, "b") == later
    assert not store.advance(consumer=INBOX_CONSUMER, owner="a", cursor=InboxCursor(T0 + timedelta(hours=1)), lease_seconds=30)
    # A released lease is free at once.
    store.release(consumer=INBOX_CONSUMER, owner="b")
    assert _claim(store, "a") == later
    with pytest.raises(InboxCursorSiteConflict):
        store.claim(consumer=INBOX_CONSUMER, site="other.site", owner="a", lease_seconds=30, initial=later)


def test_the_cursor_rules_on_sqlite(sqlite_factory) -> None:
    _rules(sqlite_factory)


def test_times_round_trip_as_aware_utc_with_microseconds(sqlite_factory) -> None:
    store = SqlAlchemyInboxCursorStore(sqlite_factory, now=_Clock())
    _claim(store, "a")
    precise = InboxCursor(datetime(2026, 10, 29, 9, 1, 2, 345678, tzinfo=UTC), "m")
    store.advance(consumer=INBOX_CONSUMER, owner="a", cursor=precise, lease_seconds=30)
    stored = _claim(store, "a")
    assert stored == precise and stored.modified.tzinfo is UTC


def test_invalid_names_are_refused_before_any_write(sqlite_factory) -> None:
    store = SqlAlchemyInboxCursorStore(sqlite_factory, now=_Clock())
    for bad in ("", " padded", "x" * 65):
        with pytest.raises(ValueError):
            store.claim(consumer=INBOX_CONSUMER, site=SITE, owner=bad, lease_seconds=30, initial=InboxCursor(T0))
    with Session(sqlite_factory.kw["bind"]) as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(RavenInboxCursor)) == 0


@pytest.mark.non_rag_mariadb
def test_the_cursor_rules_at_the_migrated_mariadb_head(migrated_native_schema) -> None:
    assert migrated_native_schema.dialect.name in ("mysql", "mariadb")
    factory = sessionmaker(migrated_native_schema)
    with factory.begin() as session:
        session.execute(sa.delete(RavenInboxCursor))
    _rules(factory)


@pytest.mark.non_rag_mariadb
def test_two_pollers_racing_for_a_new_cursor_get_exactly_one_lease(migrated_native_schema) -> None:
    factory = sessionmaker(migrated_native_schema)
    with factory.begin() as session:
        session.execute(sa.delete(RavenInboxCursor))
    barrier = Barrier(2)
    store = SqlAlchemyInboxCursorStore(factory)

    def claim(owner: str):
        barrier.wait(timeout=10)
        return _claim(store, owner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["a", "b"]))
    assert sum(result is not None for result in results) == 1
    with factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(RavenInboxCursor)) == 1
