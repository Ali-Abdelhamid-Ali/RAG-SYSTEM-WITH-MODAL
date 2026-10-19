"""Authoritative SQL UTC clock and portable millisecond conversion."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import text


def at(milliseconds: int) -> datetime:
    return datetime(1970, 1, 1) + timedelta(milliseconds=milliseconds)


def millis(value: datetime) -> int:
    normalized = value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    elapsed = normalized - datetime(1970, 1, 1)
    return (elapsed.days * 86_400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000


def db_now(session) -> datetime:
    # Use the authoritative DB clock, never a caller-supplied permit clock.
    if session.bind.dialect.name in {"mysql", "mariadb"}:
        return session.scalar(text("SELECT UTC_TIMESTAMP(3)"))
    # SQLite is an offline test adapter (not a supported production database).
    return datetime.now(UTC).replace(tzinfo=None)
