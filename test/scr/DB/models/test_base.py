"""Mirrors UTC helpers in ``scr/DB/models/base.py``."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.dialects import mysql

from scr.DB.migration import active_metadata, include_name
from scr.DB.models import Chat, Message
from scr.DB.models.base import (
    UTC_DATETIME,
    Base,
    RetiredBase,
    normalize_utc,
    utc_now,
    utc_timestamp,
)


def test_utc_helpers_use_utc_values_and_mariadb_microseconds() -> None:
    assert utc_now().tzinfo is None
    assert normalize_utc(datetime(2026, 1, 1)).tzinfo is UTC
    assert "UTC_TIMESTAMP(6)" in str(utc_timestamp().compile(dialect=mysql.dialect()))
    assert "DATETIME" in str(UTC_DATETIME.compile(dialect=mysql.dialect()))


# --- Retired projections cannot be recreated ------------------------------

def test_retired_projection_tables_are_absent_from_the_creatable_metadata() -> None:
    """``Base.metadata.create_all`` must not resurrect a deliberately dropped
    schema.  ``20261002_retire_legacy_chat_projection`` drops ``chats`` and
    ``messages`` irreversibly; the ORM classes survive only for legacy
    repository paths."""

    assert {"chats", "messages"}.isdisjoint(Base.metadata.tables)
    assert {"user_memory_facts", "message_feedback", "rag_chat_jobs"} <= set(Base.metadata.tables)
    # The pure logging tables dropped by ``20261016_drop_trace_tables`` (M8.2)
    # have no model left, so ``create_all`` cannot recreate them either.
    assert {"model_runs", "chat_events", "training_examples", "rag_library_audit"}.isdisjoint(Base.metadata.tables)
    assert set(RetiredBase.metadata.tables) == {"chats", "messages"}
    assert Chat.__table__.metadata is RetiredBase.metadata
    assert Message.__table__.metadata is RetiredBase.metadata


def test_retired_classes_stay_mapped_and_keep_their_relationship() -> None:
    """Separate metadata, one declarative registry: the legacy repositories in
    ``scr/DB/crud`` still join these two entities."""

    assert Chat.messages.property.mapper.class_ is Message
    assert Message.chat.property.mapper.class_ is Chat
    assert Chat.__table__.name == "chats" and Message.__table__.name == "messages"


def test_active_metadata_still_excludes_the_retired_tables_by_name() -> None:
    """The name filter and the metadata split must agree."""

    target = active_metadata(Base.metadata)
    assert {"chats", "messages"}.isdisjoint(target.tables)
    # ``tabUser`` used to be copied in so retained owner foreign keys could
    # resolve.  There are none left, so the ERP table is simply absent -- which
    # is what the two guards below always claimed and no longer have to
    # compensate for.  An ERP table reappearing here is a regression.
    assert not any(name.startswith("tab") for name in target.tables)
    assert include_name("chats", "table", {}) is False
    assert include_name("messages", "table", {}) is False
    assert include_name("tabUser", "table", {}) is False
    assert include_name("user_memory_facts", "table", {}) is False
    for dropped in ("model_runs", "chat_events", "training_examples", "rag_library_audit"):
        assert include_name(dropped, "table", {}) is False
