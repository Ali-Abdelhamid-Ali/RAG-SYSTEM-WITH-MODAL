"""What counts as a question image, declared once (platform).

The Raven reader, the native image reference and the mobile API all accept
the same images: PNG, JPEG or WebP by their magic bytes (never a name or a
header), at most ``MAX_IMAGE_BYTES``.
"""

from __future__ import annotations

__all__ = ["IMAGE_MEDIA_TYPES", "MAX_IMAGE_BYTES", "sniff_image_media_type"]

MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_MEDIA_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/webp"})


def sniff_image_media_type(content: bytes) -> str | None:
    """The image type from its magic bytes; never from a name or a header."""

    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None
