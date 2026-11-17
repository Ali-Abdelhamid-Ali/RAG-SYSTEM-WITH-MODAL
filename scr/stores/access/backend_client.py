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
    identity_epoch: str | None = None


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str
    # Only server-verified native attachments may reach the active MedMo
    # transport.  History/summary records remain text-only.  ``images`` is the
    # question's images in send order (2026-11-03: up to MAX_QUESTION_IMAGES);
    # ``image`` stays as the first of them, so a one-image caller is unchanged.
    image: VerifiedNativeImageAttachment | None = None
    images: tuple[VerifiedNativeImageAttachment, ...] = ()

    def __post_init__(self) -> None:
        images = tuple(self.images) or ((self.image,) if self.image is not None else ())
        if self.image is not None and images[0] is not self.image:
            raise ValueError("ChatMessage image must be the first of its images")
        object.__setattr__(self, "images", images)
        object.__setattr__(self, "image", images[0] if images else None)
