"""Immutable native image-reference boundaries without a gateway or Frappe site."""
from __future__ import annotations

from hashlib import sha256

import pytest

from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment


def _reference(content: bytes = b"\x89PNG\r\n\x1a\nsynthetic") -> NativeImageAttachmentReference:
    return NativeImageAttachmentReference(
        attachment_id="raven-image-message", source_message_id="raven-question-message", source_revision=3,
        server_handle="private-file-opaque-id", media_type="image/png", byte_size=len(content),
        sha256=sha256(content).hexdigest(),
    )


def test_verified_native_image_reference_is_canonical_and_omits_bytes() -> None:
    content = b"\x89PNG\r\n\x1a\nsynthetic"
    image = VerifiedNativeImageAttachment(_reference(content), content)

    assert image.reference.canonical_json == (
        '{"attachment_id":"raven-image-message","byte_size":17,"media_type":"image/png",'
        '"server_handle":"private-file-opaque-id","sha256":"'
        + sha256(content).hexdigest()
        + '","source_message_id":"raven-question-message","source_revision":3}'
    )
    assert content.decode("latin1") not in image.reference.canonical_json
    assert image.data_uri.startswith("data:image/png;base64,")


@pytest.mark.parametrize("field,value", [("media_type", "image/gif"), ("byte_size", 0), ("sha256", "A" * 64)])
def test_native_image_reference_rejects_unbounded_or_unsupported_metadata(field, value) -> None:
    values = dict(
        attachment_id="raven-image-message", source_message_id="raven-question-message", source_revision=3,
        server_handle="private-file-opaque-id", media_type="image/png", byte_size=3, sha256=sha256(b"abc").hexdigest(),
    )
    values[field] = value
    with pytest.raises(ValueError):
        NativeImageAttachmentReference(**values)


def test_verified_image_rejects_changed_bytes_even_when_metadata_looks_valid() -> None:
    with pytest.raises(ValueError, match="digest"):
        VerifiedNativeImageAttachment(_reference(b"safe"), b"evil")
