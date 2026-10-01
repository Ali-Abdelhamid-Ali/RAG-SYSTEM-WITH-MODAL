"""Autogenerate guards: Alembic owns only the RAG chat tables."""

from __future__ import annotations

from typing import Any

from sqlalchemy import MetaData

from .external_user import external_user_table


HISTORICAL_OWNED_TABLES = frozenset({
    "chats", "messages", "rag_chat_jobs", "user_memory_facts", "model_runs", "chat_events",
    "message_feedback", "retrieval_results", "training_examples",
})

# Historical revisions must retain authority to create and then retire the
# projection tables on a fresh database.  Active metadata and autogenerate,
# however, must not propose recreating projections after the cutover.
ACTIVE_OWNED_TABLES = HISTORICAL_OWNED_TABLES - {"chats", "messages"}
# Compatibility name for historical tests and handwritten revisions.  It must
# not be used as the active autogenerate filter.
OWNED_TABLES = HISTORICAL_OWNED_TABLES


def owned_table_name(name: str) -> str:
    """Fail closed when a handwritten migration names a non-RAG table.

    Alembic's autogenerate filters narrow reflected objects, but they cannot
    constrain arbitrary SQL in a handwritten revision. Revisions use this
    helper for every table operation they own.
    """

    if name not in HISTORICAL_OWNED_TABLES:
        raise RuntimeError(f"RAG migrations do not own table {name!r}")
    return name


def include_name(name: str | None, type_: str, parent_names: dict[str, str]) -> bool:
    """Prevent reflection of ERP tables and their dependent objects."""

    if type_ == "table":
        return name in ACTIVE_OWNED_TABLES
    table_name = parent_names.get("table_name")
    return table_name is None or table_name in ACTIVE_OWNED_TABLES


def include_object(
    object_: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Second autogenerate guard for reflected constraints and indexes."""

    if type_ == "table":
        return name in ACTIVE_OWNED_TABLES
    table = getattr(object_, "table", None)
    return table is None or table.name in ACTIVE_OWNED_TABLES


def active_metadata(metadata: MetaData) -> MetaData:
    """Copy only active owned tables for Alembic comparison.

    ``Base.metadata`` intentionally remains complete so historical unit tests
    and old revisions can build their fixtures.  Alembic's active target must
    not contain the retired projection models, otherwise an autogenerate pass
    could propose recreating them after the guarded drop.
    """

    target = MetaData()
    # Resolve retained owner foreign keys without making ERP's table active
    # Alembic metadata. ``include_name``/``include_object`` still reject it.
    external_user_table.to_metadata(target)
    for table in metadata.tables.values():
        if table.name in ACTIVE_OWNED_TABLES:
            table.to_metadata(target)
    return target
