"""Mirrors `scr/DB/models/chat_event.py` structural contract."""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from scr.DB.models.chat_event import ChatEvent


OWNER = "synthetic.student@example.invalid"


def test_chat_event_columns_support_server_received_focus_evidence() -> None:
    assert {"id", "ui_session_id", "event_type", "bucket_started_at", "received_at", "raven_provenance_key"} <= set(ChatEvent.__table__.c.keys())


def test_the_legacy_bucket_constraint_is_keyed_on_the_retired_projection_column() -> None:
    """Documents why the native window cannot come from this constraint."""

    constraint = next(
        item for item in ChatEvent.__table__.constraints
        if item.name == "uq_chat_events_session_type_bucket"
    )
    assert [column.name for column in constraint.columns] == [
        "chat_id", "ui_session_id", "event_type", "bucket_started_at"
    ]
    assert ChatEvent.__table__.c.chat_id.nullable is True
    # The index that actually bounds the native window.
    provenance = next(
        index for index in ChatEvent.__table__.indexes
        if index.name == "uq_chat_events_raven_provenance_key"
    )
    assert provenance.unique is True
    assert [column.name for column in provenance.columns] == ["raven_provenance_key"]


def _insert_native_event(connection, *, session_id, event_type, bucket, provenance_key) -> None:
    connection.execute(
        text(
            "INSERT INTO chat_events "
            "(id, chat_id, raven_owner_user_id, raven_site, raven_channel_id, "
            " raven_provenance_key, ui_session_id, event_type, bucket_started_at, received_at) "
            "VALUES (:id, NULL, :owner, 'synthetic.test', 'thread-a', :key, "
            ":session_id, :event_type, :bucket, UTC_TIMESTAMP(6))"
        ),
        {
            "id": uuid4().hex,
            "owner": OWNER,
            "key": provenance_key,
            "session_id": session_id,
            "event_type": event_type,
            "bucket": bucket,
        },
    )


@pytest.mark.non_rag_mariadb
def test_mariadb_null_chat_id_makes_the_legacy_bucket_constraint_inert_for_native_rows(
    migrated_native_schema,
) -> None:
    """MariaDB treats NULLs in a unique index as distinct.

    Two native rows that are identical on every column of
    ``uq_chat_events_session_type_bucket`` except its NULL ``chat_id`` are both
    accepted.  This is the behaviour that makes the legacy constraint unable to
    bound the documented 15-second window for native events.
    """

    session_id = uuid4().hex
    bucket = datetime(2026, 10, 5, 12, 0, 0)
    with migrated_native_schema.begin() as connection:
        _insert_native_event(
            connection, session_id=session_id, event_type="focus", bucket=bucket,
            provenance_key="a" * 64,
        )
        _insert_native_event(
            connection, session_id=session_id, event_type="focus", bucket=bucket,
            provenance_key="b" * 64,
        )
        stored = connection.execute(
            text(
                "SELECT COUNT(*) FROM chat_events "
                "WHERE chat_id IS NULL AND ui_session_id = :session_id"
            ),
            {"session_id": session_id},
        ).scalar_one()
    assert stored == 2


@pytest.mark.non_rag_mariadb
def test_mariadb_enforces_the_native_fifteen_second_window_through_the_provenance_key(
    migrated_native_schema,
) -> None:
    """The window is enforced -- by the provenance-key index, not the bucket key."""

    session_id = uuid4().hex
    bucket = datetime(2026, 10, 5, 12, 0, 15)
    key = "c" * 64
    with migrated_native_schema.begin() as connection:
        _insert_native_event(
            connection, session_id=session_id, event_type="focus", bucket=bucket,
            provenance_key=key,
        )
    with pytest.raises(DBAPIError) as failure:
        with migrated_native_schema.begin() as connection:
            _insert_native_event(
                connection, session_id=session_id, event_type="focus", bucket=bucket,
                provenance_key=key,
            )
    assert "uq_chat_events_raven_provenance_key" in str(failure.value)
