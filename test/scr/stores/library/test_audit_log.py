"""Mirror of ``scr/stores/library/audit_log.py`` (M8.2, 2026-10-12).

``rag_library_audit`` was dropped; an audit event is a ``rag.library.audit``
log line that exists only if the mutation's transaction committed.
"""
from __future__ import annotations

from hashlib import sha256
import logging
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from scr.stores.library.audit_log import actor_reference, queue_library_audit


def _lines(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "rag.library.audit"]


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with Session(engine) as value:
        yield value
    engine.dispose()


def test_an_audit_event_is_logged_once_and_only_after_commit(session, caplog) -> None:
    caplog.set_level(logging.INFO, logger="rag.library.audit")
    resource_id, version_id = uuid4(), uuid4()
    session.begin()
    queue_library_audit(
        session, actor_user_id="moderator@example.invalid", action="version_activated",
        resource_id=resource_id, version_id=version_id,
    )
    assert _lines(caplog) == []
    session.commit()
    assert _lines(caplog) == [
        f"library_audit action=version_activated resource_id={resource_id} version_id={version_id} "
        f"node_id=- actor_ref={actor_reference('moderator@example.invalid')}"
    ]
    session.begin()
    session.commit()
    assert len(_lines(caplog)) == 1, "a later commit must not repeat an emitted event"


def test_a_rolled_back_mutation_leaves_no_audit_line(session, caplog) -> None:
    caplog.set_level(logging.INFO, logger="rag.library.audit")
    session.begin()
    queue_library_audit(session, actor_user_id="student@example.invalid", action="resource_created", resource_id=uuid4())
    session.rollback()
    session.begin()
    session.commit()
    assert _lines(caplog) == []


def test_the_actor_identity_never_reaches_the_line_and_bad_input_is_refused(session) -> None:
    reference = actor_reference("student@example.invalid")
    assert reference == sha256(b"student@example.invalid").hexdigest()[:16]
    assert "student" not in reference
    for bad in ("", "Resource Created", "x" * 49, "drop;table"):
        with pytest.raises(ValueError, match="action"):
            queue_library_audit(session, actor_user_id="student@example.invalid", action=bad)
    with pytest.raises(ValueError, match="UUIDs"):
        queue_library_audit(session, actor_user_id="student@example.invalid", action="resource_created", resource_id="not-a-uuid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="actor"):
        queue_library_audit(session, actor_user_id="", action="resource_created")
