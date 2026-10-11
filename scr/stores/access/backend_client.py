"""Trusted identity and chat-message value objects shared across the API.

``StudentAccessContext`` is the identity the authenticated Raven bridge has
already verified; ``ChatMessage`` is one bounded history entry handed to the
answer model.  The host-supplied catalog, ingestion-queue and chat-context
ports that used to live here (``FileCatalog``, ``ResourceCatalog``,
``IngestionJobQueue``, ``ChatContext`` and their record types) were read only
by the retired ``request_context`` accessors and were removed with them on
2026-10-06; copies are in ``.cache/deleted-archive-20261005/``.
"""

from __future__ import annotations

from dataclasses import dataclass

from scr.integrations.raven_multimodal import VerifiedNativeImageAttachment


@dataclass(frozen=True)
class StudentAccessContext:
    """Identity and enrolments verified by the parent application's auth layer."""

    user_id: str
    role: str
    course_offering_ids: tuple[str, ...]

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str
    # Only a server-verified native attachment may reach the active MedMo
    # transport.  History/summary records remain text-only.
    image: VerifiedNativeImageAttachment | None = None
