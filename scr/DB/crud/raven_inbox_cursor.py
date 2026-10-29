"""``InboxCursorStore`` over ``rag_raven_inbox_cursors`` (WS2).

Every method is one short transaction that locks the one cursor row
(``SELECT ... FOR UPDATE``), so two poller processes can never both advance
it: the lease is taken only when free, expired or already ours, and an
``advance`` is refused once the lease belongs to someone else.  The cursor
only moves forward.  Times are stored as naive UTC (the schema's convention)
and returned aware.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError, OperationalError

from scr.DB.models.raven_inbox_cursor import RavenInboxCursor
from scr.integrations.frappe_rest.inbox import InboxCursor

__all__ = ["InboxCursorSiteConflict", "SqlAlchemyInboxCursorStore"]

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
