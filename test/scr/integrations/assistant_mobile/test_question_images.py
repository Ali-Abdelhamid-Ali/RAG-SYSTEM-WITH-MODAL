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


# --- capacity review 2026-11-09 (B9): the file store -------------------------

import os as _os
import stat as _stat

from scr.integrations.assistant_mobile import question_images as _qi


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _file_store(tmp_path, *, min_free_bytes=0, sweep_seconds=60):
    clock = _Clock()
    return _qi.FileMobileImageStore(tmp_path, min_free_bytes=min_free_bytes, sweep_seconds=sweep_seconds, clock=clock), clock


def test_the_file_store_keeps_an_image_private_until_it_expires(tmp_path) -> None:
    store, clock = _file_store(tmp_path)
    key = _qi._key("mobile:c1", "m1", 0)
    store.put(key, b"image-bytes", ttl_seconds=600)
    [path] = [item for item in tmp_path.iterdir()]
    assert _stat.S_IMODE(path.stat().st_mode) == 0o600 and path.name == key[len(_qi._KEY_PREFIX):]
    assert store.get(key) == b"image-bytes"
    clock.now += 601
    assert store.get(key) is None and not path.exists(), "an expired image reads as gone and is removed"
    store.put(key, b"again", ttl_seconds=600)
    store.delete(key)
    store.delete(key)
    assert store.get(key) is None


def test_the_file_store_refuses_a_key_that_is_not_an_image_key(tmp_path) -> None:
    store, _clock = _file_store(tmp_path)
    for bad in ("../etc/passwd", _qi._KEY_PREFIX + "../x", _qi._KEY_PREFIX + "A" * 64, "other:" + "a" * 64):
        with pytest.raises(ValueError):
            store.put(bad, b"x", ttl_seconds=600)


def test_the_file_store_refuses_below_its_free_space_floor(tmp_path) -> None:
    store, _clock = _file_store(tmp_path, min_free_bytes=1024 ** 5)
    with pytest.raises(OSError, match="free-space floor"):
        store.put(_qi._key("mobile:c1", "m1", 0), b"x", ttl_seconds=600)
    assert list(tmp_path.iterdir()) == []


def test_the_sweep_removes_expired_images_and_stale_temporaries_only(tmp_path) -> None:
    store, clock = _file_store(tmp_path, sweep_seconds=60)
    old, fresh = _qi._key("mobile:c1", "old", 0), _qi._key("mobile:c1", "fresh", 0)
    store.put(old, b"old", ttl_seconds=600)
    stale_tmp, new_tmp = tmp_path / ".tmp-stale", tmp_path / ".tmp-new"
    stale_tmp.write_bytes(b"x")
    new_tmp.write_bytes(b"x")
    _os.utime(stale_tmp, (clock.now - 90_000, clock.now - 90_000))
    _os.utime(new_tmp, (clock.now, clock.now))
    clock.now += 601
    store.put(fresh, b"fresh", ttl_seconds=600)
    names = {item.name for item in tmp_path.iterdir()}
    assert names == {fresh[len(_qi._KEY_PREFIX):], ".tmp-new"}


def test_the_file_store_needs_a_writable_directory(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="missing or not writable"):
        _qi.FileMobileImageStore(tmp_path / "absent", min_free_bytes=0, sweep_seconds=60)


def test_the_image_store_settings_choose_and_validate_the_store(tmp_path) -> None:
    default = _qi.MobileImageStoreSettings.from_environment({})
    assert (default.kind, default.min_free_bytes, default.sweep_seconds) == ("redis", 2 * 1024 ** 3, 60)
    chosen = _qi.MobileImageStoreSettings.from_environment({
        "ASSISTANT_MOBILE_IMAGE_STORE": "file", "ASSISTANT_MOBILE_IMAGE_DIR": str(tmp_path),
        "ASSISTANT_MOBILE_IMAGE_MIN_FREE_BYTES": "0", "ASSISTANT_MOBILE_IMAGE_SWEEP_SECONDS": "5",
    })
    assert isinstance(_qi.mobile_image_store(chosen, redis_url="redis://unused"), _qi.FileMobileImageStore)
    for bad in ({"ASSISTANT_MOBILE_IMAGE_STORE": "s3"}, {"ASSISTANT_MOBILE_IMAGE_STORE": "file"},
                {"ASSISTANT_MOBILE_IMAGE_STORE": "file", "ASSISTANT_MOBILE_IMAGE_DIR": "relative/dir"},
                {"ASSISTANT_MOBILE_IMAGE_MIN_FREE_BYTES": "-1"}, {"ASSISTANT_MOBILE_IMAGE_SWEEP_SECONDS": "0"},
                {"ASSISTANT_MOBILE_IMAGE_SWEEP_SECONDS": "soon"}):
        with pytest.raises(ValueError, match="ASSISTANT_MOBILE_IMAGE"):
            _qi.MobileImageStoreSettings.from_environment(bad)


def test_a_staged_image_round_trips_through_the_file_store(tmp_path) -> None:
    store, _clock = _file_store(tmp_path)
    stager = _qi.MobileImageStager(store, ttl_seconds=600)
    resolver = _qi.MobileQuestionImageResolver(store)
    reference = stager.stage(channel_id="mobile:c1", message_id="m1", content=PNG)
    verified = resolver.read_verified_image(access=None, channel_id="mobile:c1", reference=reference)
    assert verified.reference == reference
    stager.forget(channel_id="mobile:c1", message_id="m1")
    assert [item for item in tmp_path.iterdir()] == []
