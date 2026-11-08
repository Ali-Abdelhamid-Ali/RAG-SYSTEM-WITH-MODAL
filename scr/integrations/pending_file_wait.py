"""An answer that waits for the files sent with its question (B9, release 2026-11-08).

A Raven question sent with student files (one ``message_batch_id``) is
accepted at once with the files' library staging keys
(``rag_chat_jobs.pending_file_keys_json``).  After each claim, before the
channel lease, the dispatcher reads every key's state through
``PendingFileStates`` and decides here:

* any file refused by indexing -> ``failed`` (terminal ``file_staging_failed``,
  a fixed notice);
* any file not yet found or still indexing, or its state unreadable ->
  ``wait`` (requeued as ``file_staging`` under the one queue deadline,
  ``answer_queue_wait``; the GPU's readiness is never asked);
* every file ready -> ``ready`` with their private resource ids, which widen
  the job's one chosen course.

This module is the port and the pure decision; it performs no I/O.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

__all__ = [
    "PendingFileState",
    "PendingFileStates",
    "PendingFilesDecision",
    "pending_files_decision",
]

PendingFileStatus = Literal["processing", "ready", "failed"]


@dataclass(frozen=True, slots=True)
class PendingFileState:
    """One staged file as the waiting answer sees it."""

    status: PendingFileStatus
    resource_id: UUID | None = None


@runtime_checkable
class PendingFileStates(Protocol):
    """The library's state of one file the student staged (consumer-owned port).

    ``None`` means no file is staged under the key yet.  A student whose
    library identity is denied reads every file as ``failed``.
    """

    def pending_file_state(self, *, owner_user_id: str, idempotency_key: str) -> PendingFileState | None: ...


@dataclass(frozen=True, slots=True)
class PendingFilesDecision:
    """``wait``, ``failed``, or ``ready`` with the files' resource ids in send order."""

    outcome: Literal["wait", "ready", "failed"]
    resource_ids: tuple[UUID, ...] = ()


def pending_files_decision(states: Sequence[PendingFileState | None]) -> PendingFilesDecision:
    """Decide from every key's state, in send order (``None``: not staged or unreadable)."""

    if not states:
        raise ValueError("a waiting answer names at least one file")
    if any(state is not None and state.status == "failed" for state in states):
        return PendingFilesDecision("failed")
    if any(state is None or state.status != "ready" or state.resource_id is None for state in states):
        return PendingFilesDecision("wait")
    ordered = tuple(dict.fromkeys(state.resource_id for state in states if state is not None))
    return PendingFilesDecision("ready", tuple(value for value in ordered if value is not None))
