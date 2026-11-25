"""``InboxCursorStore`` over ``rag_raven_inbox_cursors`` (WS2).

Every method is one short transaction that locks the one cursor row
(``SELECT ... FOR UPDATE``), so two poller processes can never both advance
it: the lease is taken only when free, expired or already ours, and an
``advance`` is refused once the lease belongs to someone else.  The cursor
only moves forward.  Times are stored as naive UTC (the schema's convention)
and returned aware.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import local
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from sqlalchemy.exc import IntegrityError, OperationalError

from scr.DB.models.raven_inbox_cursor import RavenInboxCursor
from scr.integrations.frappe_rest.inbox import ChannelScan, INBOX_CONSUMER, InboxCursor, InboxUnavailable
from scr.integrations.frappe_rest.delivery import ReplyReservation, RavenReplyUnavailable, RavenReplyTerminal

__all__ = ["InboxCursorSiteConflict", "SqlAlchemyInboxCursorStore", "SqlAlchemyReplyReservationStore"]

_MAX_OWNER = 64
_MAX_CONSUMER = 64


class InboxCursorSiteConflict(RuntimeError):
    """The cursor row belongs to another Raven site; never reuse it silently."""


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _bounded(value: str, limit: int, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or value != value.strip():
        raise ValueError(f"inbox {name} is invalid")
    return value


class SqlAlchemyInboxCursorStore:
    """The durable cursor and its lease; ``now`` is injectable for tests."""

    def __init__(self, session_factory: Callable[[], Any], *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._session_factory = session_factory
        self._now = now

    def claim(
        self, *, consumer: str, site: str, owner: str, lease_seconds: float, initial: InboxCursor
    ) -> InboxCursor | None:
        consumer = _bounded(consumer, _MAX_CONSUMER, "consumer")
        owner = _bounded(owner, _MAX_OWNER, "owner")
        site = _bounded(site, 255, "site")
        try:
            return self._claim(consumer=consumer, site=site, owner=owner, lease_seconds=lease_seconds, initial=initial)
        except (IntegrityError, OperationalError):
            # Another poller inserted the row first (a duplicate key, or the
            # InnoDB deadlock two gap-locked inserts end in); its lease decides.
            return self._claim(consumer=consumer, site=site, owner=owner, lease_seconds=lease_seconds, initial=initial)

    def _claim(
        self, *, consumer: str, site: str, owner: str, lease_seconds: float, initial: InboxCursor
    ) -> InboxCursor | None:
        now = _naive(self._now())
        expires = now + timedelta(seconds=lease_seconds)
        with self._session_factory() as session:
            with session.begin():
                row = session.get(RavenInboxCursor, consumer, with_for_update=True)
                if row is None:
                    session.add(
                        RavenInboxCursor(
                            consumer=consumer,
                            site=site,
                            cursor_modified=_naive(initial.modified),
                            cursor_message_id=initial.message_id,
                            lease_owner=owner,
                            lease_expires_at=expires,
                            updated_at=now,
                        )
                    )
                    session.flush()
                    return initial
                if row.site != site:
                    raise InboxCursorSiteConflict("the inbox cursor row belongs to another site")
                held_by_other = (
                    row.lease_owner is not None
                    and row.lease_owner != owner
                    and row.lease_expires_at is not None
                    and row.lease_expires_at > now
                )
                if held_by_other:
                    return None
                row.lease_owner = owner
                row.lease_expires_at = expires
                row.updated_at = now
                return InboxCursor(_aware(row.cursor_modified), row.cursor_message_id)

    def advance(self, *, consumer: str, owner: str, cursor: InboxCursor, lease_seconds: float) -> bool:
        now = _naive(self._now())
        with self._session_factory() as session:
            with session.begin():
                row = session.get(RavenInboxCursor, _bounded(consumer, _MAX_CONSUMER, "consumer"), with_for_update=True)
                if (
                    row is None
                    or row.lease_owner != owner
                    or row.lease_expires_at is None
                    or row.lease_expires_at <= now
                ):
                    return False
                stored = InboxCursor(_aware(row.cursor_modified), row.cursor_message_id)
                if cursor.key() > stored.key():
                    row.cursor_modified = _naive(cursor.modified)
                    row.cursor_message_id = cursor.message_id
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                row.updated_at = now
                return True

    def release(self, *, consumer: str, owner: str) -> None:
        now = _naive(self._now())
        with self._session_factory() as session:
            with session.begin():
                row = session.get(RavenInboxCursor, _bounded(consumer, _MAX_CONSUMER, "consumer"), with_for_update=True)
                if row is not None and row.lease_owner == owner:
                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.updated_at = now

    def load_channel_scan(self, *, consumer: str, site: str) -> ChannelScan | None:
        with self._session_factory() as session:
            row = session.get(RavenInboxCursor, _bounded(consumer, 64, "consumer"))
            if row is None:
                return None
            if row.site != site:
                raise InboxCursorSiteConflict("the channel scan belongs to another site")
            return ChannelScan.model_validate_json(row.scan_json) if row.scan_json else None

    def pending_channel_scans(self, *, site: str, mode: str) -> list[ChannelScan]:
        with self._session_factory() as session:
            payloads = session.scalars(select(RavenInboxCursor.scan_json).where(
                RavenInboxCursor.site == site, RavenInboxCursor.consumer.like(f"scan:{mode}:%"),
                RavenInboxCursor.scan_json.is_not(None),
            )).all()
        return [scan for payload in payloads if not (scan := ChannelScan.model_validate_json(payload)).complete]

    def save_channel_scan(self, *, consumer: str, site: str, scan: ChannelScan | None, owner: str | None) -> None:
        now = _naive(self._now())
        with self._session_factory() as session, session.begin():
            if owner is not None:
                parent = session.get(RavenInboxCursor, INBOX_CONSUMER, with_for_update=True)
                if (parent is None or parent.site != site or parent.lease_owner != owner
                        or parent.lease_expires_at is None or parent.lease_expires_at <= now):
                    raise InboxUnavailable("the inbox scan lease was lost")
            row = session.get(RavenInboxCursor, _bounded(consumer, 64, "consumer"), with_for_update=True)
            if row is not None and row.site != site:
                raise InboxCursorSiteConflict("the channel scan belongs to another site")
            if scan is None:
                if row is not None:
                    session.delete(row)
                return
            if row is None:
                row = RavenInboxCursor(consumer=consumer, site=site, cursor_modified=_naive(scan.lower_modified))
                session.add(row)
            row.scan_json = scan.model_dump_json()
            row.updated_at = now


class SqlAlchemyReplyReservationStore:
    """Reply reservations in namespaced rows of the existing inbox ledger.

    MariaDB GET_LOCK is connection-scoped, so commits before Raven I/O do not
    release writer exclusion. No expiring lease can hand a live send to another
    writer. A lost connection releases the lock; the committed reserved row
    still prohibits another send. See the publisher's precise guarantee.
    """

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory
        self._held = local()

    @staticmethod
    def _consumer(key: str) -> str:
        from hashlib import sha256
        return "reply:" + sha256(key.encode("utf-8")).hexdigest()[:56]

    @contextmanager
    def hold(self, *, key: str, site: str, channel_id: str) -> Iterator[ReplyReservation]:
        key = _bounded(key, 255, "reply key")
        site = _bounded(site, 255, "site")
        channel_id = _bounded(channel_id, 255, "reply channel")
        with self._session_factory() as session:
            bind = session.get_bind()
            engine = getattr(bind, "engine", bind)
        consumer = self._consumer(key)
        with engine.connect() as connection:
            if connection.dialect.name not in {"mysql", "mariadb"}:
                raise RuntimeError("reply reservations require MariaDB")
            acquired = connection.execute(text("SELECT GET_LOCK(:key, 0)"), {"key": consumer}).scalar_one() == 1
            connection.commit()
            if not acquired:
                raise RavenReplyUnavailable("the reply writer is busy")
            try:
                with Session(connection) as session, session.begin():
                    row = session.get(RavenInboxCursor, consumer)
                    created = row is None
                    if row is None:
                        row = RavenInboxCursor(
                            consumer=consumer, site=site, cursor_modified=datetime.now(UTC).replace(tzinfo=None),
                            reply_key=key, reply_channel_id=channel_id, delivery_state="reserved",
                            delivery_final_started=False,
                        )
                        session.add(row)
                        session.flush()
                    if row.reply_key != key or row.site != site or row.reply_channel_id != channel_id:
                        raise RavenReplyTerminal("the reply key belongs to another target")
                    reservation = ReplyReservation(created, row.cursor_message_id, bool(row.delivery_final_started))
                # The reservation transaction is committed before send_message.
                # All bookkeeping uses this same connection: a saturated pool
                # must not require a second slot while every slot holds a lock.
                self._held.connections = getattr(self._held, "connections", {})
                self._held.connections[key] = connection
                try:
                    yield reservation
                finally:
                    self._held.connections.pop(key, None)
            finally:
                try:
                    connection.rollback()
                    released = connection.execute(text("SELECT RELEASE_LOCK(:key)"), {"key": consumer}).scalar_one()
                    connection.commit()
                    if released != 1:
                        connection.invalidate()
                except Exception:
                    connection.invalidate()
                    raise

    @contextmanager
    def _locked_session(self, key: str) -> Iterator[Session]:
        connection = getattr(self._held, "connections", {}).get(key)
        if connection is None:
            raise RavenReplyUnavailable("the reply writer lock is missing")
        held = connection.execute(text("SELECT IS_USED_LOCK(:key) = CONNECTION_ID()"),
                                  {"key": self._consumer(key)}).scalar_one() == 1
        connection.commit()
        if not held:
            raise RavenReplyUnavailable("the reply writer lock was lost")
        with Session(connection) as session, session.begin():
            yield session

    def record_sent(self, *, key: str, message_id: str) -> None:
        with self._locked_session(key) as session:
            row = session.get(RavenInboxCursor, self._consumer(key), with_for_update=True)
            if row is None or row.reply_key != key:
                raise RavenReplyUnavailable("the reply reservation is missing")
            if row.cursor_message_id is not None and row.cursor_message_id != message_id:
                raise RavenReplyTerminal("the reply reservation already names another message")
            row.cursor_message_id = _bounded(message_id, 255, "reply name")
            row.delivery_state = "sent"
            row.updated_at = datetime.now(UTC).replace(tzinfo=None)

    def mark_final(self, *, key: str) -> None:
        with self._locked_session(key) as session:
            row = session.get(RavenInboxCursor, self._consumer(key), with_for_update=True)
            if row is None or row.reply_key != key:
                raise RavenReplyUnavailable("the reply reservation is missing")
            row.delivery_final_started = True
            row.updated_at = datetime.now(UTC).replace(tzinfo=None)


    def discard_unsent(self, *, key: str) -> None:
        with self._locked_session(key) as session:
            row = session.get(RavenInboxCursor, self._consumer(key), with_for_update=True)
            if row is None or row.reply_key != key or row.cursor_message_id is not None or row.delivery_final_started:
                raise RavenReplyUnavailable("the reply reservation cannot be discarded")
            session.delete(row)
