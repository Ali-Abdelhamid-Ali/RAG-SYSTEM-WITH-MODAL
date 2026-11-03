"""The image a student sends with a mobile question (2026-11-03; composition root).

A Raven question's image is a file in the Raven channel, read again by the
dispatcher through ``FrappeRestRavenReader``.  A mobile question has no Raven
file, so its bytes wait in Redis (``RAVEN_CHAT_REDIS_URL``, shared by the API
and the dispatcher) under a key bound to the question's channel and message
(the channel binds the student), for at most ``image_max_age_seconds``:

* the API (``MobileImageStager.stage``) checks the image (``scr.shared.
  image_type``: PNG/JPEG/WebP by magic bytes, at most ``MAX_IMAGE_BYTES``),
  stores it and returns the same ``NativeImageAttachmentReference`` a Raven
  image has, which goes into the question's selection (``images=``);
* the dispatcher reads it back through ``MobileQuestionImageResolver`` (the
  two methods the Raven reader has), behind ``MobileChannelImageRouter``;
* the mobile delivery forgets it once the answer (or the failure notice) is
  stored; the TTL removes an image whose question never finished.

So a mobile image is answered by the very image path a Raven image is.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Any, Protocol

from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.integrations.raven_native_source import RavenNativeSourceDenied
from scr.shared.image_input import ImageInputRefused, ImageInputSettings, prepare_question_image
from scr.shared.image_type import MAX_IMAGE_BYTES, MAX_QUESTION_IMAGES, sniff_image_media_type
from scr.shared.mobile_channel import is_mobile_channel

__all__ = [
    "MobileChannelImageRouter",
    "MobileImageStager",
    "MobileQuestionImageResolver",
    "RedisMobileImageStore",
    "forget_question_image",
    "mobile_image_attachment_id",
]

_KEY_PREFIX = "rag:mobile-question-image:"
_REDIS_TIMEOUT_SECONDS = 2


class ImageBytesStore(Protocol):
    def put(self, key: str, content: bytes, *, ttl_seconds: int) -> None: ...

    def get(self, key: str) -> bytes | None: ...

    def delete(self, key: str) -> None: ...


class RedisMobileImageStore:
    """``ImageBytesStore`` over Redis (binary values, every key with a TTL)."""

    def __init__(self, redis_url: str) -> None:
        import redis

        self._client = redis.Redis.from_url(
            redis_url, decode_responses=False,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS, socket_timeout=_REDIS_TIMEOUT_SECONDS,
        )

    def put(self, key: str, content: bytes, *, ttl_seconds: int) -> None:
        self._client.set(key, content, ex=ttl_seconds)

    def get(self, key: str) -> bytes | None:
        value = self._client.get(key)
        return bytes(value) if value is not None else None

    def delete(self, key: str) -> None:
        self._client.delete(key)


def _key(channel_id: str, message_id: str, index: int = 0) -> str:
    return _KEY_PREFIX + sha256(f"{channel_id}\n{message_id}\n{index}".encode("utf-8")).hexdigest()


def mobile_image_attachment_id(message_id: str, index: int = 0) -> str:
    """The attachment id of the ``index``-th image of a mobile question (send order)."""

    return f"image:{message_id}:{index}"


def _image_index(message_id: str, attachment_id: str) -> int:
    for index in range(MAX_QUESTION_IMAGES):
        if attachment_id == mobile_image_attachment_id(message_id, index):
            return index
    raise RavenNativeSourceDenied("mobile question image does not belong to this question")


def _reference(*, message_id: str, index: int, key: str, content: bytes) -> NativeImageAttachmentReference:
    return NativeImageAttachmentReference(
        attachment_id=mobile_image_attachment_id(message_id, index),
        source_message_id=message_id,
        source_revision=0,
        server_handle=key,
        media_type=sniff_image_media_type(content),  # type: ignore[arg-type]
        byte_size=len(content),
        sha256=sha256(content).hexdigest(),
    )


class MobileImageStager:
    """The API side: check and store one question image, or forget it."""

    def __init__(self, store: ImageBytesStore, *, ttl_seconds: int,
                 image_settings: ImageInputSettings | None = None) -> None:
        self._store = store
        self._ttl_seconds = ttl_seconds
        self._image_settings = image_settings or ImageInputSettings()

    @property
    def max_input_bytes(self) -> int:
        """The largest raw image file a student may send (before preparation)."""

        return self._image_settings.max_input_bytes

    def stage(self, *, channel_id: str, message_id: str, content: bytes, index: int = 0) -> NativeImageAttachmentReference:
        """``ValueError`` for a file that is not a readable image; the reference otherwise.

        The stored bytes are the model-ready JPEG (``scr.shared.image_input``):
        any accepted format, DICOM included, resized to what MedMO reads.
        """

        try:
            content = prepare_question_image(content, self._image_settings)
        except ImageInputRefused as refused:
            raise ValueError(str(refused)) from None
        if len(content) > MAX_IMAGE_BYTES or sniff_image_media_type(content) is None:
            raise ValueError("not an accepted image")
        if not 0 <= index < MAX_QUESTION_IMAGES:
            raise ValueError("too many images")
        key = _key(channel_id, message_id, index)
        reference = _reference(message_id=message_id, index=index, key=key, content=content)
        self._store.put(key, content, ttl_seconds=self._ttl_seconds)
        return reference

    def forget(self, *, channel_id: str, message_id: str) -> None:
        forget_question_image(self._store, channel_id=channel_id, message_id=message_id)


def forget_question_image(store: ImageBytesStore, *, channel_id: str, message_id: str) -> None:
    """Drop every stored image of one mobile question (the API and the mobile delivery both call it)."""

    for index in range(MAX_QUESTION_IMAGES):
        store.delete(_key(channel_id, message_id, index))


class MobileQuestionImageResolver:
    """The dispatcher side: the Raven reader's two image methods, for mobile questions."""

    def __init__(self, store: ImageBytesStore) -> None:
        self._store = store

    def _content(self, channel_id: str, message_id: str, index: int) -> tuple[str, bytes]:
        key = _key(channel_id, message_id, index)
        content = self._store.get(key)
        if content is None:
            raise RavenNativeSourceDenied("mobile question image is gone")
        return key, content

    def resolve_image_reference(
        self, *, access: Any, channel_id: str, question_message_id: str, question_source_revision: int,
        attachment_id: str,
    ) -> NativeImageAttachmentReference:
        del access  # the channel binds the student (``mobile_channel_id``)
        if question_source_revision != 0:
            raise RavenNativeSourceDenied("mobile question image does not belong to this question")
        index = _image_index(question_message_id, attachment_id)
        key, content = self._content(channel_id, question_message_id, index)
        try:
            return _reference(message_id=question_message_id, index=index, key=key, content=content)
        except ValueError:
            raise RavenNativeSourceDenied("mobile question image is not an accepted image") from None

    def read_verified_image(
        self, *, access: Any, channel_id: str, reference: NativeImageAttachmentReference
    ) -> VerifiedNativeImageAttachment:
        del access
        index = _image_index(reference.source_message_id, reference.attachment_id)
        key, content = self._content(channel_id, reference.source_message_id, index)
        if key != reference.server_handle:
            raise RavenNativeSourceDenied("mobile question image evidence changed")
        try:
            return VerifiedNativeImageAttachment(reference=reference, content=content)
        except ValueError:
            raise RavenNativeSourceDenied("mobile question image evidence changed") from None


class MobileChannelImageRouter:
    """Mobile channels to ``MobileQuestionImageResolver``, every other channel to the Raven reader."""

    def __init__(self, *, raven: Any, mobile: MobileQuestionImageResolver) -> None:
        self._raven = raven
        self._mobile = mobile

    def _for(self, channel_id: object) -> Any:
        return self._mobile if is_mobile_channel(channel_id) else self._raven

    def resolve_image_reference(self, *, channel_id: str, **arguments: Any) -> NativeImageAttachmentReference:
        return self._for(channel_id).resolve_image_reference(channel_id=channel_id, **arguments)

    def read_verified_image(self, *, channel_id: str, **arguments: Any) -> VerifiedNativeImageAttachment:
        return self._for(channel_id).read_verified_image(channel_id=channel_id, **arguments)

    def __getattr__(self, name: str) -> Any:
        # Anything else the Raven reader offers (``close``, ...) is Raven's.
        return getattr(self._raven, name)
