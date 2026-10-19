"""Mirror of ``scr/stores/library/audit_log.py`` (M8.2, 2026-10-12).

``rag_library_audit`` was dropped; an audit event is one ``library_audit``
safe event (``scr.observability.log_metric``) that exists only if the
mutation's transaction committed.
"""
from __future__ import annotations

import io
import json
import logging
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import scr.stores.library.audit_log as audit_log
from scr.observability import configure_safe_namespace_logging
from scr.stores.library.audit_log import AUDIT_EVENT, queue_library_audit


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with Session(engine) as value:
        yield value
    engine.dispose()


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(audit_log, "log_metric", lambda event, **fields: calls.append((event, fields)) or True)
    return calls


def test_an_audit_event_is_logged_once_and_only_after_commit(session, emitted) -> None:
    resource_id, version_id = uuid4(), uuid4()
    session.begin()
    queue_library_audit(
        session, actor_user_id="moderator@example.invalid", action="version_activated",
        resource_id=resource_id, version_id=version_id,
    )
    assert emitted == []
    session.commit()
    assert emitted == [(AUDIT_EVENT, {
        "audit_action": "version_activated",
        "audit_resource_id": str(resource_id),
        "audit_version_id": str(version_id),
    })]
    session.begin()
    session.commit()
    assert len(emitted) == 1, "a later commit must not repeat an emitted event"


def test_a_rolled_back_mutation_leaves_no_audit_line(session, emitted) -> None:
    session.begin()
    queue_library_audit(session, actor_user_id="student@example.invalid", action="resource_created", resource_id=uuid4())
    session.rollback()
    session.begin()
    session.commit()
    assert emitted == []


def test_the_actor_identity_never_reaches_the_event_and_bad_input_is_refused(session, emitted) -> None:
    session.begin()
    queue_library_audit(session, actor_user_id="student@example.invalid", action="resource_created", resource_id=uuid4())
    session.commit()
    assert len(emitted) == 1
    rendered = json.dumps(emitted)
    assert "student" not in rendered and "actor" not in rendered, "no actor field, not even a hash"
    for bad in ("", "Resource Created", "x" * 49, "drop;table"):
        with pytest.raises(ValueError, match="action"):
            queue_library_audit(session, actor_user_id="student@example.invalid", action=bad)
    with pytest.raises(ValueError, match="UUIDs"):
        queue_library_audit(session, actor_user_id="student@example.invalid", action="resource_created", resource_id="not-a-uuid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="actor"):
        queue_library_audit(session, actor_user_id="", action="resource_created")


def test_the_production_formatter_keeps_the_audit_fields(session) -> None:
    """The review finding: a plain ``LOGGER.info`` line reached the JSON
    formatter as an empty ``application_log``.  Drive the real handler."""

    metrics = logging.getLogger("rag.metrics")
    saved = (list(metrics.handlers), metrics.level, metrics.propagate)
    for handler in list(metrics.handlers):
        metrics.removeHandler(handler)
    buffer = io.StringIO()
    try:
        configure_safe_namespace_logging("rag.metrics", stream=buffer)
        resource_id, version_id, node_id = uuid4(), uuid4(), uuid4()
        session.begin()
        queue_library_audit(
            session, actor_user_id="student@example.invalid", action="version_activated",
            resource_id=resource_id, version_id=version_id, node_id=node_id,
        )
        session.commit()
        # The handler writes from its own daemon thread; wait, bounded.
        deadline = time.monotonic() + 5
        while AUDIT_EVENT not in buffer.getvalue() and time.monotonic() < deadline:
            time.sleep(0.01)
        records = [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]
    finally:
        for handler in list(metrics.handlers):
            metrics.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        for handler in saved[0]:
            metrics.addHandler(handler)
        metrics.setLevel(saved[1])
        metrics.propagate = saved[2]
    audit = [record for record in records if record.get("event") == AUDIT_EVENT]
    assert len(audit) == 1, records
    assert audit[0]["audit_action"] == "version_activated"
    assert audit[0]["audit_resource_id"] == str(resource_id)
    assert audit[0]["audit_version_id"] == str(version_id)
    assert audit[0]["audit_node_id"] == str(node_id)
    assert "student" not in json.dumps(audit[0])
