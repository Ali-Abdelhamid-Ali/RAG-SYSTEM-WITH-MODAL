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

Where the bytes wait is a setting (``MobileImageStoreSettings``, capacity
review 2026-11-09, B9): ``redis`` (the chat Redis, as before) or ``file`` (a
directory on a volume the API and the dispatcher share).  In the chat Redis a
burst of images fills its ``noeviction`` memory and then refuses the chat
leases and streams of *every* question; on disk they are kept apart from that
coordination state (bulkhead) and bounded by a free-space floor instead of a
fixed memory reservation on the data server.

So a mobile image is answered by the very image path a Raven image is.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, Mapping, Protocol
from uuid import UUID, uuid4

from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.integrations.raven_native_source import RavenNativeSourceDenied
from scr.shared.image_input import ImageInputRefused, ImageInputSettings, prepare_question_image
from scr.shared.image_type import MAX_IMAGE_BYTES, MAX_QUESTION_IMAGES, sniff_image_media_type
from scr.shared.mobile_channel import is_mobile_channel

__all__ = [
    "FileMobileImageStore",
    "MobileChannelImageRouter",
    "MobileImageStager",
    "MobileImageStoreSettings",
    "MobileQuestionImageResolver",
    "RedisMobileImageStore",
    "forget_question_image",
    "mobile_image_attachment_id",
    "mobile_image_store",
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


MobileImageStoreKind = Literal["redis", "file"]
_STORE_KINDS: tuple[MobileImageStoreKind, ...] = ("redis", "file")
_GIB = 1024 ** 3
_MAX_MIN_FREE_BYTES = 1024 * _GIB
_MAX_IMAGE_AGE_SECONDS = 86_400  # ``ASSISTANT_MOBILE_IMAGE_MAX_AGE_SECONDS`` upper bound


@dataclass(frozen=True)
class MobileImageStoreSettings:
    """Where a mobile question's image bytes wait (B9).

    ``min_free_bytes``: a ``file`` store refuses a new image (503, retry)
    rather than fill the disk below this floor.  ``sweep_seconds``: how often
    a writing process removes expired files (an answered question's image is
    deleted at delivery; the sweep only catches unfinished ones).
    """

    kind: MobileImageStoreKind = "redis"
    directory: str = ""
    min_free_bytes: int = 2 * _GIB
    sweep_seconds: int = 60

    def __post_init__(self) -> None:
        if self.kind not in _STORE_KINDS:
            raise ValueError(f"ASSISTANT_MOBILE_IMAGE_STORE must be one of {', '.join(_STORE_KINDS)}")
        if self.kind == "file" and not (self.directory and Path(self.directory).is_absolute()):
            raise ValueError("ASSISTANT_MOBILE_IMAGE_DIR must be an absolute directory for the file store")
        if isinstance(self.min_free_bytes, bool) or not isinstance(self.min_free_bytes, int) or not (
            0 <= self.min_free_bytes <= _MAX_MIN_FREE_BYTES
        ):
            raise ValueError("ASSISTANT_MOBILE_IMAGE_MIN_FREE_BYTES must be an integer 0..1 TiB")
        if isinstance(self.sweep_seconds, bool) or not isinstance(self.sweep_seconds, int) or not (
            1 <= self.sweep_seconds <= 3_600
        ):
            raise ValueError("ASSISTANT_MOBILE_IMAGE_SWEEP_SECONDS must be an integer 1..3600")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "MobileImageStoreSettings":
        def integer(name: str, default: int) -> int:
            raw = (environ.get(name) or str(default)).strip()
            try:
                return int(raw)
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None

        return cls(
            kind=(environ.get("ASSISTANT_MOBILE_IMAGE_STORE") or "redis").strip(),  # type: ignore[arg-type]
            directory=(environ.get("ASSISTANT_MOBILE_IMAGE_DIR") or "").strip(),
            min_free_bytes=integer("ASSISTANT_MOBILE_IMAGE_MIN_FREE_BYTES", 2 * _GIB),
            sweep_seconds=integer("ASSISTANT_MOBILE_IMAGE_SWEEP_SECONDS", 60),
        )


_FILE_NAME = re.compile(r"[0-9a-f]{64}")


class FileMobileImageStore:
    """``ImageBytesStore`` over a directory: one 0600 file per image, its expiry in the file's mtime.

    A write is a temporary file renamed into place, so a reader never sees a
    partial image.  An expired file reads as gone and is removed.
    """

    def __init__(self, directory: str | Path, *, min_free_bytes: int, sweep_seconds: int,
                 clock: Any = time.time) -> None:
        self._root = Path(directory)
        if not self._root.is_dir() or not os.access(self._root, os.W_OK | os.X_OK):
            raise RuntimeError("the mobile image directory is missing or not writable")
        self._min_free_bytes = min_free_bytes
        self._sweep_seconds = sweep_seconds
        self._clock = clock
        self._last_sweep = 0.0
        self._sweep_lock = threading.Lock()

    def _path(self, key: str) -> Path:
        name = key[len(_KEY_PREFIX):] if key.startswith(_KEY_PREFIX) else ""
        if not _FILE_NAME.fullmatch(name):
            raise ValueError("not a mobile image key")
        return self._root / name

    def put(self, key: str, content: bytes, *, ttl_seconds: int) -> None:
        self._put(key, content, ttl_seconds=ttl_seconds, temporary=self._root / f".tmp-{uuid4().hex}")

    def put_reserved(self, key: str, content: bytes, *, ttl_seconds: int, reservation_id: UUID) -> None:
        if not isinstance(reservation_id, UUID):
            raise ValueError("invalid image reservation")
        temporary = self._root / f".reserved-{reservation_id.hex}"
        temporary.unlink(missing_ok=True)  # Caller holds this reservation's flock.
        self._put(key, content, ttl_seconds=ttl_seconds, temporary=temporary)

    def delete_reserved_temp(self, reservation_id: UUID) -> None:
        if not isinstance(reservation_id, UUID):
            raise ValueError("invalid image reservation")
        (self._root / f".reserved-{reservation_id.hex}").unlink(missing_ok=True)

    def _put(self, key: str, content: bytes, *, ttl_seconds: int, temporary: Path) -> None:
        path = self._path(key)
        if shutil.disk_usage(self._root).free - len(content) < self._min_free_bytes:
            raise OSError("the mobile image store is below its free-space floor")
        self._sweep_if_due()
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
            expires = self._clock() + ttl_seconds
            os.utime(temporary, (expires, expires))
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            if path.stat().st_mtime <= self._clock():
                path.unlink(missing_ok=True)
                return None
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def _sweep_if_due(self) -> None:
        now = self._clock()
        if now - self._last_sweep < self._sweep_seconds or not self._sweep_lock.acquire(blocking=False):
            return
        try:
            self._last_sweep = now
            with os.scandir(self._root) as entries:
                for entry in entries:
                    try:
                        modified = entry.stat(follow_symlinks=False).st_mtime
                    except FileNotFoundError:
                        continue
                    expired = modified <= now if _FILE_NAME.fullmatch(entry.name) else (
                        entry.name.startswith(".tmp-") and modified <= now - _MAX_IMAGE_AGE_SECONDS
                    )
                    if expired:
                        Path(entry.path).unlink(missing_ok=True)
        finally:
            self._sweep_lock.release()


def mobile_image_store(settings: MobileImageStoreSettings, *, redis_url: str) -> "ImageBytesStore":
    """The configured store (composition roots only)."""

    if settings.kind == "file":
        return FileMobileImageStore(
            settings.directory, min_free_bytes=settings.min_free_bytes, sweep_seconds=settings.sweep_seconds,
        )
    return RedisMobileImageStore(redis_url)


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

    def stage(self, *, channel_id: str, message_id: str, content: bytes, index: int = 0,
              reservation_id: UUID | None = None) -> NativeImageAttachmentReference:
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
        if reservation_id is not None:
            if not isinstance(self._store, FileMobileImageStore):
                raise ValueError("reserved image store is unsupported")
            self._store.put_reserved(key, content, ttl_seconds=self._ttl_seconds, reservation_id=reservation_id)
        else:
            self._store.put(key, content, ttl_seconds=self._ttl_seconds)
        return reference

    def forget(self, *, channel_id: str, message_id: str) -> None:
        forget_question_image(self._store, channel_id=channel_id, message_id=message_id)


def forget_question_image(store: ImageBytesStore, *, channel_id: str, message_id: str) -> None:
    """Drop every stored image of one mobile question (the API and the mobile delivery both call it)."""

    for index in range(MAX_QUESTION_IMAGES):
        forget_question_image_index(store, channel_id=channel_id, message_id=message_id, index=index)


def forget_question_image_index(store: ImageBytesStore, *, channel_id: str, message_id: str, index: int) -> None:
    """Drop one specifically evidenced image using the existing storage key."""
    if type(index) is not int or not 0 <= index < MAX_QUESTION_IMAGES:
        raise ValueError("invalid question image index")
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
