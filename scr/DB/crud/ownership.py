"""Owner-scope primitives shared by the conversation, answering and analytics stores.

These two names outlived the retired legacy projection they were first written
for, so they live here rather than in any one slice's repository:

* ``ChatNotFound`` is the owner-scoped "absent or not yours" refusal.  Native
  memory (``memory.py``) and the job ledger (``jobs.py``) raise it, and the
  analytics repository both raises and catches it.  It is a ``PermissionError``
  so every route that maps ``PermissionError`` to 404 keeps doing so.
* ``DevSessionOwner`` is the validated owner value for rows written by the
  retired local-anonymous development chat.  ``model_runs``, ``chat_events``
  and ``user_memory_facts`` still carry a ``dev_session_id`` column, and the
  administrator analytics report can still scope a window to one digest, so
  the analytics repository keeps discriminating on this type.

Both previously lived in ``crud/chat.py`` and ``crud/dev_session.py``, which
were deleted with the legacy (non-native) persistence mode.  The class objects
are unchanged; only their module moved.

This module imports nothing but ``scr.DB.validation`` (technical
infrastructure), so it is classified as platform: every slice may depend on
it and it depends on no slice.
"""

from __future__ import annotations

from dataclasses import dataclass

from scr.DB.validation import validate_dev_session_digest


class ChatNotFound(PermissionError):
    """An owner-scoped conversation record is absent or belongs to someone else."""


@dataclass(frozen=True)
class DevSessionOwner:
    """A digest supplied by the local-only route after capability validation."""

    digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "digest", validate_dev_session_digest(self.digest))
