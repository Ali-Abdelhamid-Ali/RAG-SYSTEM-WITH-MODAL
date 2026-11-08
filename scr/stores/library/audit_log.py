"""Library audit events as safe structured log records, emitted only after commit.

Until M8.2 (2026-10-12) every library mutation also inserted a row into
``rag_library_audit``.  That table was pure logging, and the owner's decision
("نشيل جداول التسجيل البحت بس") dropped it with ``model_runs``,
``chat_events`` and ``training_examples``.  The same facts are now one
``library_audit`` event per action, written through the application's one
safe-field policy (``scr.observability.log_metric``)::

    {"event": "library_audit", "audit_action": "<action>",
     "audit_resource_id": "<uuid>", "audit_version_id": "<uuid>",
     "audit_node_id": "<uuid>", "request_id": ..., "trace_id": ...}

* It goes through ``log_metric`` on purpose.  The JSON formatter that every
  ``rag``/``raven`` handler uses drops the message and arguments of any record
  that is not in this controlled shape, so a plain ``LOGGER.info(...)`` line
  reached production as an empty ``application_log`` with no action and no
  ids.  ``log_metric`` also installs its handler itself, so the event is
  emitted in a process that configured no logging (a tool or the worker).
* ``audit_action`` is one of the literal action names the library uses
  (``resource_created``, ``version_staged``, ...); anything else is refused
  before it is queued.  The ids are the library's own UUIDs; absent ones are
  omitted.  The ambient ``request_id``/``trace_id`` of the committing request
  are attached by ``log_metric``.
* The actor is deliberately **not** logged, not even hashed.  An unkeyed hash
  of an ERP user name (usually a guessable e-mail) is reversible by a
  dictionary, and the only keyed pseudonym this system has
  (``RAG_TRACE_PSEUDONYM_KEY_FILE``, ``scr/trace_redaction.py``) is not
  loaded by the API process.  ``actor_user_id`` is still required and
  validated, so restoring a keyed actor pseudonym later is a change here only.
* A row used to be written in the caller's transaction, so a rolled-back
  mutation left no audit row.  The event keeps that property: it is queued on
  the session and emitted by an ``after_commit`` listener; a rollback
  discards it.
"""

from __future__ import annotations

import re
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from scr.observability import log_metric

#: ``session.info`` key holding the events queued in the open transaction.
_PENDING = "rag_library_audit_events"
_ACTION = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
#: The safe event name (``scr.observability._EVENTS``).
AUDIT_EVENT = "library_audit"

__all__ = ["AUDIT_EVENT", "queue_library_audit"]


def queue_library_audit(
    session: Session,
    *,
    actor_user_id: str,
    action: str,
    resource_id: UUID | None = None,
    version_id: UUID | None = None,
    node_id: UUID | None = None,
) -> None:
    """Queue one audit event; it is emitted only if the transaction commits."""

    if not isinstance(action, str) or not _ACTION.match(action):
        raise ValueError("library audit action is invalid")
    for value in (resource_id, version_id, node_id):
        if value is not None and not isinstance(value, UUID):
            raise ValueError("library audit identifiers must be UUIDs")
    if not isinstance(actor_user_id, str) or not actor_user_id:
        raise ValueError("library audit actor is invalid")
    session.info.setdefault(_PENDING, []).append((action, resource_id, version_id, node_id))


def _fields(action: str, resource_id: UUID | None, version_id: UUID | None, node_id: UUID | None) -> dict[str, str]:
    fields = {"audit_action": action}
    for key, value in (
        ("audit_resource_id", resource_id), ("audit_version_id", version_id), ("audit_node_id", node_id),
    ):
        if value is not None:
            fields[key] = str(value)
    return fields


@event.listens_for(Session, "after_commit")
def _emit_after_commit(session: Session) -> None:
    # SQLAlchemy also fires ``after_commit`` when a SAVEPOINT is released
    # (``begin_nested``, B2): the outer transaction can still roll back, so
    # nothing is emitted until the root commits.
    if session.in_nested_transaction():
        return
    pending = session.info.pop(_PENDING, None)
    if not pending:
        return
    for action, resource_id, version_id, node_id in pending:
        try:
            log_metric(AUDIT_EVENT, **_fields(action, resource_id, version_id, node_id))
        except Exception:  # noqa: BLE001 - a lost audit event never fails a committed write
            continue


@event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
    # A rolled-back SAVEPOINT keeps the outer transaction's queued events.
    if session.in_nested_transaction():
        return
    session.info.pop(_PENDING, None)
