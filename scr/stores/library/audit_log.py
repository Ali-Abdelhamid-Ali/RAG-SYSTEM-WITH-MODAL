"""Library audit events as structured log lines, emitted only after commit.

Until M8.2 (2026-10-12) every library mutation also inserted a row into
``rag_library_audit``.  That table was pure logging, and the owner's decision
("نشيل جداول التسجيل البحت بس") dropped it with ``model_runs``,
``chat_events`` and ``training_examples``.  The same facts are now one log
line on the ``rag.library.audit`` logger per action, in this fixed shape::

    library_audit action=<action> resource_id=<uuid|-> version_id=<uuid|-> node_id=<uuid|-> actor_ref=<16 hex>

* ``action`` is one of the literal action names the library already used
  (``resource_created``, ``version_staged``, ...); anything else is refused
  before it is queued.
* The ids are the library's own UUIDs.  The actor's identity is never logged:
  ``actor_ref`` is the first 16 hex characters of the SHA-256 of the
  identity, enough to group one actor's actions and nothing more.
* A row used to be written in the caller's transaction, so a rolled-back
  mutation left no audit row.  The log keeps that property: an event is queued
  on the session and emitted by an ``after_commit`` listener; a rollback
  discards it.
"""

from __future__ import annotations

from hashlib import sha256
import logging
import re
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

LOGGER = logging.getLogger("rag.library.audit")

#: ``session.info`` key holding the events queued in the open transaction.
_PENDING = "rag_library_audit_events"
_ACTION = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")

__all__ = ["actor_reference", "queue_library_audit"]


def actor_reference(actor_user_id: str) -> str:
    """A non-reversible-by-design grouping key for one actor; never the identity."""

    return sha256(actor_user_id.encode("utf-8")).hexdigest()[:16]


def queue_library_audit(
    session: Session,
    *,
    actor_user_id: str,
    action: str,
    resource_id: UUID | None = None,
    version_id: UUID | None = None,
    node_id: UUID | None = None,
) -> None:
    """Queue one audit event; it is logged only if the transaction commits."""

    if not isinstance(action, str) or not _ACTION.match(action):
        raise ValueError("library audit action is invalid")
    for value in (resource_id, version_id, node_id):
        if value is not None and not isinstance(value, UUID):
            raise ValueError("library audit identifiers must be UUIDs")
    if not isinstance(actor_user_id, str) or not actor_user_id:
        raise ValueError("library audit actor is invalid")
    session.info.setdefault(_PENDING, []).append(
        (action, resource_id, version_id, node_id, actor_reference(actor_user_id))
    )


def _text(value: UUID | None) -> str:
    return str(value) if value is not None else "-"


@event.listens_for(Session, "after_commit")
def _emit_after_commit(session: Session) -> None:
    pending = session.info.pop(_PENDING, None)
    if not pending:
        return
    for action, resource_id, version_id, node_id, actor_ref in pending:
        try:
            LOGGER.info(
                "library_audit action=%s resource_id=%s version_id=%s node_id=%s actor_ref=%s",
                action, _text(resource_id), _text(version_id), _text(node_id), actor_ref,
            )
        except Exception:  # noqa: BLE001 - a lost audit line never fails a committed write
            continue


@event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
    session.info.pop(_PENDING, None)
