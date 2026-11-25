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


@pytest.mark.non_rag_mariadb
def test_reply_reservation_is_committed_unique_and_shared_between_publishers(migrated_native_schema):
    from threading import Event
    from uuid import uuid4
    from scr.DB.crud.raven_inbox_cursor import SqlAlchemyReplyReservationStore
    from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher, RavenReplyUnavailable
    from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, FakeFrappe, raven_conversation

    factory = sessionmaker(migrated_native_schema)
    fake = FakeFrappe()
    raven_conversation(fake)
    key = str(uuid4())
    entered, release = Event(), Event()
    client = fake.client()
    original = client.send_message
    def paused_send(*args, **kwargs):
        # A separate connection sees reserved before send starts.
        with factory() as session:
            row = session.scalar(sa.select(RavenInboxCursor).where(RavenInboxCursor.reply_key == key))
            assert row.delivery_state == "reserved" and row.cursor_message_id is None
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)
    client.send_message = paused_send
    first = FrappeRestReplyPublisher(client, reservations=SqlAlchemyReplyReservationStore(factory))
    second = FrappeRestReplyPublisher(fake.client(), reservations=SqlAlchemyReplyReservationStore(factory))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(first._post_placeholder, channel_id=CHANNEL, question_message_id="q2", reply_key=key)
        try:
            assert entered.wait(3)
            with pytest.raises(RavenReplyUnavailable):
                second._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=key)
        finally:
            release.set()
        reply = pending.result(timeout=3)
    assert second._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=key) == reply
    second._publish_final(reply=reply, text_html="<p>final answer</p>")
    assert first._publish_notice(reply=reply, reply_key=key, text_html="<p>late notice</p>") is False
    assert fake.sent == 1 and fake.documents["Raven Message"][reply.message_id]["text"] == "<p>final answer</p>"
    with factory() as session:
        row = session.scalar(sa.select(RavenInboxCursor).where(RavenInboxCursor.reply_key == key))
        assert row.delivery_state == "sent" and row.cursor_message_id == reply.message_id
        assert row.delivery_final_started is True
    with factory() as session, pytest.raises(sa.exc.IntegrityError), session.begin():
        session.add(RavenInboxCursor(consumer="collision", site=SITE, cursor_modified=T0, reply_key=key))
        session.flush()


@pytest.mark.non_rag_mariadb
def test_reserved_crash_recovers_exact_message_after_a_new_store_is_created(migrated_native_schema):
    from uuid import uuid4
    from scr.DB.crud.raven_inbox_cursor import SqlAlchemyReplyReservationStore
    from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher, RavenReplyUnavailable
    from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, FakeFrappe, raven_conversation

    factory = sessionmaker(migrated_native_schema)
    fake = FakeFrappe()
    raven_conversation(fake)
    client = fake.client()
    key = str(uuid4())
    send = client.send_message
    def interrupted(*args, **kwargs):
        send(*args, **kwargs)
        raise RuntimeError("synthetic lost response")
    client.send_message = interrupted
    first = FrappeRestReplyPublisher(client, reservations=SqlAlchemyReplyReservationStore(factory))
    with pytest.raises(RuntimeError):
        first._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=key)
    second = FrappeRestReplyPublisher(fake.client(), reservations=SqlAlchemyReplyReservationStore(factory))
    reply = second._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=key)
    assert fake.sent == 1 and reply.message_id == "reply-1"
    missing = str(uuid4())
    store = SqlAlchemyReplyReservationStore(factory)
    with store.hold(key=missing, site=client.settings.base_url, channel_id=CHANNEL):
        pass  # process died after reservation, before the send
    with pytest.raises(RavenReplyUnavailable):
        second._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=missing)
    assert fake.sent == 1


def test_channel_scan_round_trips_across_store_restart_and_checks_lease(sqlite_factory):
    from scr.integrations.frappe_rest.inbox import ChannelScan, InboxUnavailable
    clock = _Clock()
    store = SqlAlchemyInboxCursorStore(sqlite_factory, now=clock)
    _claim(store, "a")
    scan = ChannelScan(channel_id="dm-a", mode="poll", lower_modified=T0,
                       upper_bound=T0 + timedelta(minutes=1), before_message_id="oldest-read")
    store.save_channel_scan(consumer="scan:poll:dm-a", site=SITE, scan=scan, owner="a")
    fresh = SqlAlchemyInboxCursorStore(sqlite_factory, now=clock)
    assert fresh.load_channel_scan(consumer="scan:poll:dm-a", site=SITE) == scan
    assert fresh.pending_channel_scans(site=SITE, mode="poll") == [scan]
    clock.now += timedelta(seconds=31)
    with pytest.raises(InboxUnavailable):
        fresh.save_channel_scan(consumer="scan:poll:dm-a", site=SITE, scan=None, owner="a")
    assert fresh.load_channel_scan(consumer="scan:poll:dm-a", site=SITE) == scan


@pytest.mark.non_rag_mariadb
def test_channel_overflow_continuation_is_durable_in_mariadb(migrated_native_schema):
    from test.scr.integrations.frappe_rest.test_inbox import NOW, _world, _overflow_channel, _run
    world = _world(page_size=2)
    world.store = SqlAlchemyInboxCursorStore(sessionmaker(migrated_native_schema), now=lambda: NOW)
    _overflow_channel(world)
    first = world.poller(owner="stable-owner")
    _run(first.poll_once)
    pending = world.store.pending_channel_scans(site=first._site, mode="poll")
    assert len(pending) == 1 and pending[0].before_message_id == "backlog-005"
    for _ in range(3):
        world.store = SqlAlchemyInboxCursorStore(sessionmaker(migrated_native_schema), now=lambda: NOW)
        _run(world.poller(owner="stable-owner").poll_once)
    assert {q.message_id for q in world.acceptor.received} == {f"backlog-{i:03}" for i in range(45)}


@pytest.mark.non_rag_mariadb
def test_delivery_cursor_migration_round_trip_refuses_to_drop_durable_reservations(migrated_native_schema):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).resolve().parents[4] / "alembic/versions/20261125_int_delivery_cursor.py"
    spec = importlib.util.spec_from_file_location("int_delivery_cursor_revision", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    assert revision.down_revision == "20261125_l4_library_lineage"
    names = {"scan_json", "reply_key", "reply_channel_id", "delivery_state", "delivery_final_started"}
    with migrated_native_schema.begin() as connection:
        connection.execute(sa.text("INSERT INTO rag_raven_inbox_cursors "
                                   "(consumer, site, cursor_modified, updated_at, reply_key, delivery_state) "
                                   "VALUES ('guard', 'synthetic', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'reserved-key', 'reserved')"))
    with migrated_native_schema.connect() as connection:
        revision.op = Operations(MigrationContext.configure(connection))
        with pytest.raises(RuntimeError, match="refuses_inflight_state_loss"):
            revision.downgrade()
        connection.rollback()
        connection.execute(sa.text("DELETE FROM rag_raven_inbox_cursors"))
        connection.commit()
        try:
            revision.downgrade()
            connection.commit()
            assert names.isdisjoint({c["name"] for c in sa.inspect(connection).get_columns("rag_raven_inbox_cursors")})
        finally:
            connection.rollback()
            revision.upgrade()
            connection.commit()
        assert names <= {c["name"] for c in sa.inspect(connection).get_columns("rag_raven_inbox_cursors")}


@pytest.mark.non_rag_mariadb
def test_reply_reservation_uses_one_connection_even_with_a_single_slot_pool(migrated_native_schema):
    from uuid import uuid4
    from scr.DB.crud.raven_inbox_cursor import SqlAlchemyReplyReservationStore
    from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
    from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, FakeFrappe, raven_conversation
    engine = sa.create_engine(migrated_native_schema.url, pool_size=1, max_overflow=0, pool_timeout=0.1,
                              hide_parameters=True)
    try:
        fake = FakeFrappe()
        raven_conversation(fake)
        publisher = FrappeRestReplyPublisher(fake.client(), reservations=SqlAlchemyReplyReservationStore(sessionmaker(engine)))
        reply = publisher._post_placeholder(channel_id=CHANNEL, question_message_id="q2", reply_key=str(uuid4()))
        publisher._publish_final(reply=reply, text_html="<p>answer</p>")
        assert fake.sent == 1
    finally:
        engine.dispose()
