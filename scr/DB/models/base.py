"""SQLAlchemy base and portable UTC helpers."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import MetaData
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import DateTime


class Base(DeclarativeBase):
    """Metadata for the active RAG-owned tables only.

    ``tabUser`` is deliberately absent: it is an ERP-owned Frappe table and
    must never be created by this package's metadata.  The retired ``chats``
    and ``messages`` projections are absent too -- see ``RetiredBase``.
    """


class RetiredBase(Base):
    """Mapped, but never creatable: the retired legacy chat projections.

    ``20261002_retire_legacy_chat_projection`` drops ``chats`` and ``messages``
    after an explicit, irreversible opt-in.  The legacy (non-native)
    persistence mode and its ``crud/chat.py``/``crud/messages.py``/
    ``crud/chat_resources.py``/``crud/dev_session.py`` repositories were
    retired on 2026-10-06, and so was the separate legacy RAG controller path
    whose telemetry fed the projection arms of ``crud/analytics.py`` and
    ``crud/jobs.py``; no application module imports ``Chat`` or ``Message``
    any more.  The ORM classes survive for one reason: ``alembic/env.py``
    imports ``Chat`` and ``Message`` from ``scr.DB.models`` by name, and every
    Alembic file is frozen.  Delete them only in the same change that removes
    that import.  Leaving
    their ``Table`` objects in
    ``Base.metadata`` meant any ``Base.metadata.create_all`` -- today nobody's,
    tomorrow anybody's -- would recreate a schema the project deliberately
    deleted.  An ``__abstract__`` intermediate class keeps the shared declarative
    registry, so the ``Chat``/``Message`` relationship still resolves, while
    moving their tables into separate metadata that no caller creates.

    ``scr.DB.migration.active_metadata`` filters by table name and is unaffected;
    this is the structural guarantee behind that filter.
    """

    __abstract__ = True
    metadata = MetaData()


# MariaDB DATETIME defaults to second precision.  Chat ordering needs the
# database column to retain the microseconds supplied by UTC_TIMESTAMP(6).
# The variant is registered for BOTH dialect names on purpose: ``mysql+pymysql``
# reports dialect ``"mysql"`` even against a MariaDB server, so a ``"mysql"``-only
# variant silently stops applying the moment a URL names ``mariadb+pymysql``.
UTC_DATETIME = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")

# Measured, and deliberately NOT changed: UUID storage and sort order.
#
# A previous note here recommended migrating the 46 UUID columns to
# ``CHAR(32) CHARACTER SET ascii COLLATE ascii_bin``, on the stated ground that
# ``sa.Uuid(as_uuid=True)`` "renders as ``CHAR(32)``" on MariaDB and so costs up
# to 128 bytes per index entry in a ``utf8mb4`` table.  **That premise is wrong
# against the server this project targets, and the recommendation is withdrawn.**
#
# Measured on MariaDB 11.8 (``information_schema.COLUMNS``): all 46 UUID
# columns across the 13 active tables have ``COLUMN_TYPE = 'uuid'`` -- MariaDB's
# native 10.7+ fixed 16-byte type, not ``CHAR(32)`` and not ``utf8mb4``.  The
# storage the note proposed to save is already saved, and ``CHAR(32)
# ascii_bin`` would *double* every index entry rather than shrink it.
# ``20261010_retrieval_doc_text`` still had to move ``retrieval_results``'
# ``document_id`` off-page for the InnoDB row-size limit, but that was about
# row width, not UUID width.
#
# The second dimension nobody had priced, and the reason not to touch this
# casually: **native ``uuid`` does not sort in UUID byte order.** MariaDB
# rearranges the time fields in storage order, so ``ORDER BY <uuid column>``
# disagrees with Python's ``sorted()`` on the same values -- demonstrated
# directly, and it is why a test that had encoded SQLite's ``CHAR(32)``
# ordering failed roughly two runs in three.  Changing the column type would
# therefore change the *meaning* of every comparison on it, not just its size.
#
# Where that would be felt, audited across ``scr/``:
#   * Keyset pagination compares a UUID in SQL -- ``Message.id <
#     before.message_id`` (``scr/DB/crud/messages.py``,
#     ``scr/DB/crud/chat_resources.py``); ``TrainingExample.id`` did the same
#     until ``training_examples`` was dropped (M8.2, 2026-10-12).  These are correct
#     today because the comparison and the ``ORDER BY`` are evaluated by the
#     same engine on the same type.  A type change is still a one-time hazard:
#     a cursor minted before it, compared after it, can skip or repeat rows
#     inside a group of identical timestamps.
#   * ``scr/stores/library/core.py`` ``order_by(RagLibraryVersion.id)`` in the
#     claimed-cleanup context, which is safe only because every worker runs the
#     identical query and therefore agrees -- not because the order means
#     anything.
#   * Roughly thirty further ``order_by(..., X.id)`` clauses, every one of them
#     a deterministic tie-break after a timestamp.  A type change reorders ties
#     and nothing else.
# No site anywhere treats UUID order as semantic (no "lowest id wins" election,
# no range query over an id).
#
# Conclusion: there is nothing to gain in storage and something real to lose in
# ordering, so the representation stays as it is.  ``BINARY(16)`` remains the
# only variant that would shrink anything further, and it rewrites every stored
# value and needs a custom SQLAlchemy type -- a separate, data-migrating
# decision that must be taken with the ordering audit above in hand.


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
