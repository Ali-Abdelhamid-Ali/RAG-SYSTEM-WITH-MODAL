"""SQLAlchemy base and portable UTC helpers."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import DateTime


class Base(DeclarativeBase):
    """Metadata for the two RAG-owned tables only.

    ``tabUser`` is deliberately absent: it is an ERP-owned Frappe table and
    must never be created by this package's metadata.
    """


# MariaDB DATETIME defaults to second precision.  Chat ordering needs the
# database column to retain the microseconds supplied by UTC_TIMESTAMP(6).
UTC_DATETIME = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def utc_now() -> datetime:
    """Return a naive datetime whose value is normalized to UTC for MariaDB."""

    return datetime.now(UTC).replace(tzinfo=None)


def normalize_utc(value: datetime) -> datetime:
    """Normalize an ORM timestamp for callers; naive database values mean UTC."""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class utc_timestamp(FunctionElement):
    """UTC timestamp server default, with a SQLite form for local tests."""

    type = DateTime()
    inherit_cache = True


@compiles(utc_timestamp)
def _compile_utc_timestamp_default(element, compiler, **kwargs) -> str:
    return "CURRENT_TIMESTAMP"


@compiles(utc_timestamp, "mysql")
def _compile_mysql_utc_timestamp(element, compiler, **kwargs) -> str:
    return "UTC_TIMESTAMP(6)"
