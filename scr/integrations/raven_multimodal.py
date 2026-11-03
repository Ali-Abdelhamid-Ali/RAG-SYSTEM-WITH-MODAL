"""Typed, server-verified image attachments for one native Raven question.

Durable state stores :class:`NativeImageAttachmentReference` only.  Raw bytes
exist only in the current worker process after the bridge has re-proved the
owner/thread/question binding and SHA-256 digest.

Published interface of the ``raven`` slice for image attachments (P4,
2026-10-06): the two value objects below are the whole public surface.  The
``library`` slice's selection snapshot (``scr/DB/schemas/native_library.py``)
stores a ``NativeImageAttachmentReference`` and consumes it from here, the
owner, rather than declaring a copy.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re

from scr.shared.image_type import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES

__all__ = ["NativeImageAttachmentReference", "VerifiedNativeImageAttachment"]


_MAX_IMAGE_BYTES = MAX_IMAGE_BYTES
_IMAGE_TYPES = IMAGE_MEDIA_TYPES
_HEX = re.compile(r"^[0-9a-f]{64}$")


def _identifier(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or value != value.strip()
        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)
    ):
        raise ValueError(f"{name} is invalid")
    return value


def _revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise ValueError("image source_revision is invalid")
    return value


def _metadata(*, media_type: object, byte_size: object, digest: object) -> tuple[str, int, str]:
    if media_type not in _IMAGE_TYPES:
        raise ValueError("image media_type is unsupported")
    if isinstance(byte_size, bool) or not isinstance(byte_size, int) or not 1 <= byte_size <= _MAX_IMAGE_BYTES:
        raise ValueError("image byte_size is invalid")
    if not isinstance(digest, str) or not _HEX.fullmatch(digest):
        raise ValueError("image sha256 is invalid")
    return media_type, byte_size, digest


@dataclass(frozen=True, slots=True)
class NativeImageAttachmentReference:
    """Immutable metadata persisted with a native job, never image bytes or a URL."""

    attachment_id: str
    source_message_id: str
    source_revision: int
    server_handle: str
    media_type: str
    byte_size: int
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "attachment_id", _identifier(self.attachment_id, "image attachment_id"))
        object.__setattr__(self, "source_message_id", _identifier(self.source_message_id, "image source_message_id"))
        object.__setattr__(self, "source_revision", _revision(self.source_revision))
        object.__setattr__(self, "server_handle", _identifier(self.server_handle, "image server_handle"))
        media_type, byte_size, digest = _metadata(
            media_type=self.media_type, byte_size=self.byte_size, digest=self.sha256
        )
        object.__setattr__(self, "media_type", media_type)
        object.__setattr__(self, "byte_size", byte_size)
        object.__setattr__(self, "sha256", digest)

    @property
    def canonical_json(self) -> str:
        return json.dumps(
            {
                "attachment_id": self.attachment_id,
                "byte_size": self.byte_size,
                "media_type": self.media_type,
                "server_handle": self.server_handle,
                "sha256": self.sha256,
                "source_message_id": self.source_message_id,
                "source_revision": self.source_revision,
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )

    @property
    def digest(self) -> str:
        return sha256(self.canonical_json.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class VerifiedNativeImageAttachment:
    """A bridge-revalidated image whose bytes are valid only for this dispatch."""

    reference: NativeImageAttachmentReference
    content: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes) or len(self.content) != self.reference.byte_size:
            raise ValueError("verified image bytes do not match the reference size")
        if sha256(self.content).hexdigest() != self.reference.sha256:
            raise ValueError("verified image bytes do not match the reference digest")

    @property
    def data_uri(self) -> str:
        """Create the OpenAI-compatible data URI only at Gateway request construction."""
        from base64 import b64encode

        return f"data:{self.reference.media_type};base64,{b64encode(self.content).decode('ascii')}"
