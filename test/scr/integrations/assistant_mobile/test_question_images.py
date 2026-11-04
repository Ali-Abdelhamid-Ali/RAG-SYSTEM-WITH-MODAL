"""A mobile question's image: checked, stored under its own question, read back verified, routed by channel."""

from __future__ import annotations

from hashlib import sha256

import pytest

from scr.integrations.assistant_mobile.question_images import (
    MobileChannelImageRouter,
    MobileImageStager,
    MobileQuestionImageResolver,
    forget_question_image,
    mobile_image_attachment_id,
)
from scr.integrations.raven_native_source import RavenNativeSourceDenied
from scr.shared.image_type import MAX_IMAGE_BYTES

def _real_png() -> bytes:
    """A small, decodable PNG (the reader now prepares every image it downloads)."""

    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(out, format="PNG")
    return out.getvalue()


PNG = _real_png()
CHANNEL, MESSAGE = "mobile:" + "a" * 64, "mobile:6f1c1f4e-6c3a-4f1e-9b9a-2d5f3c1e0a11"


class _Store:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}

    def put(self, key, content, *, ttl_seconds):
        self.values[key], self.ttls[key] = content, ttl_seconds

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)


def test_a_staged_image_is_read_back_verified_by_the_dispatcher() -> None:
    store = _Store()
    reference = MobileImageStager(store, ttl_seconds=3600).stage(channel_id=CHANNEL, message_id=MESSAGE, content=PNG)
    assert (reference.attachment_id, reference.source_message_id, reference.source_revision) == (
        mobile_image_attachment_id(MESSAGE), MESSAGE, 0)
    from scr.shared.image_input import prepare_question_image
    prepared = prepare_question_image(PNG)
    assert reference.media_type == "image/png" and reference.sha256 == sha256(prepared).hexdigest()
    assert list(store.values.values()) == [prepared], "the stored bytes are the model-ready lossless PNG"
    assert set(store.ttls.values()) == {3600}
    resolver = MobileQuestionImageResolver(store)
    again = resolver.resolve_image_reference(access=None, channel_id=CHANNEL, question_message_id=MESSAGE,
                                             question_source_revision=0, attachment_id=reference.attachment_id)
    assert again == reference
    assert resolver.read_verified_image(access=None, channel_id=CHANNEL, reference=reference).content == prepared


@pytest.mark.parametrize("content", [b"", b"GIF89a....", b"\x89PNG\r\n\x1a\n" + b"\x00" * MAX_IMAGE_BYTES])
def test_only_an_accepted_image_is_staged(content) -> None:
    store = _Store()
    with pytest.raises(ValueError):
        MobileImageStager(store, ttl_seconds=600).stage(channel_id=CHANNEL, message_id=MESSAGE, content=content)
    assert store.values == {}


def test_another_question_or_channel_never_reads_the_image() -> None:
    store = _Store()
    reference = MobileImageStager(store, ttl_seconds=600).stage(channel_id=CHANNEL, message_id=MESSAGE, content=PNG)
    resolver = MobileQuestionImageResolver(store)
    with pytest.raises(RavenNativeSourceDenied):
        resolver.read_verified_image(access=None, channel_id="mobile:" + "b" * 64, reference=reference)
    with pytest.raises(RavenNativeSourceDenied):
        resolver.resolve_image_reference(access=None, channel_id=CHANNEL, question_message_id=MESSAGE,
                                         question_source_revision=0, attachment_id="image:other")
    forget_question_image(store, channel_id=CHANNEL, message_id=MESSAGE)
    with pytest.raises(RavenNativeSourceDenied, match="gone"):
        resolver.read_verified_image(access=None, channel_id=CHANNEL, reference=reference)


def test_the_router_sends_mobile_channels_to_the_store_and_the_rest_to_raven() -> None:
    class Raven:
        def read_verified_image(self, **arguments):
            return "raven"

        def close(self):
            return "closed"

    class Mobile:
        def read_verified_image(self, **arguments):
            return "mobile"

    router = MobileChannelImageRouter(raven=Raven(), mobile=Mobile())
    assert router.read_verified_image(channel_id=CHANNEL, access=None, reference=None) == "mobile"
    assert router.read_verified_image(channel_id="student _ bot", access=None, reference=None) == "raven"
    assert router.close() == "closed"
