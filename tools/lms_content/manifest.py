"""The content manifest: what to upload, where, under which licence, and what happened.

``lms-content-manifest-v1`` is one JSON file the operator writes (``items``)
and the tool completes (``result`` of each item) with an atomic replace, so an
interrupted ``apply`` leaves a valid file and a re-run skips what is done.

Item fields: ``id`` (unique), ``course`` / ``lesson`` (LMS document names),
``chapter`` (LMS Chapter name; needed for ``--target library``), ``path``
(relative to the manifest), ``sha256`` (hex of the file), ``license`` (a
non-empty statement of the right to publish), optional ``title``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from scr.integrations.frappe_rest import lms_text
from scr.integrations.library_api import student_file_media_type
from scr.integrations.lms_contract import LMS_FILE_CONTENT_TYPES, MAX_LMS_FILE_BYTES

__all__ = ["MANIFEST_FORMAT", "Manifest", "ManifestError", "ManifestItem", "check_item", "load_manifest", "save_manifest"]

MANIFEST_FORMAT = "lms-content-manifest-v1"
_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SHA = re.compile(r"[0-9a-f]{64}")
_ITEM_KEYS = {"id", "course", "chapter", "lesson", "path", "sha256", "license", "title", "result"}


class ManifestError(ValueError):
    """The manifest is malformed or refuses an item.  Names the item, never a secret."""


@dataclass(slots=True)
class ManifestItem:
    id: str
    course: str
    lesson: str
    path: str
    sha256: str
    license: str
    chapter: str | None = None
    title: str | None = None
    result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "id": self.id, "course": self.course, "lesson": self.lesson, "path": self.path,
            "sha256": self.sha256, "license": self.license,
        }
        for name in ("chapter", "title", "result"):
            value = getattr(self, name)
            if value is not None:
                document[name] = value
        return document


@dataclass(slots=True)
class Manifest:
    path: Path
    items: list[ManifestItem]

    def file_path(self, item: ManifestItem) -> Path:
        return (self.path.parent / item.path).resolve()

    def to_dict(self) -> dict[str, Any]:
        return {"format": MANIFEST_FORMAT, "items": [item.to_dict() for item in self.items]}


def _text(document: dict[str, Any], key: str, *, required: bool = True) -> str | None:
    value = document.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 512:
        raise ManifestError(f"item field {key!r} must be a non-empty trimmed string")
    return value


def load_manifest(path: Path) -> Manifest:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ManifestError("manifest is not readable JSON") from None
    if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT or not isinstance(document.get("items"), list):
        raise ManifestError(f"manifest must be {MANIFEST_FORMAT} with an items list")
    items: list[ManifestItem] = []
    seen: set[str] = set()
    for raw in document["items"]:
        if not isinstance(raw, dict) or set(raw) - _ITEM_KEYS:
            raise ManifestError("manifest item has an unknown shape")
        item_id = _text(raw, "id")
        assert item_id is not None
        if _ID.fullmatch(item_id) is None or item_id in seen:
            raise ManifestError(f"item id {item_id!r} is invalid or duplicated")
        seen.add(item_id)
        result = raw.get("result")
        if result is not None and not isinstance(result, dict):
            raise ManifestError(f"item {item_id!r} result must be an object")
        items.append(ManifestItem(
            id=item_id, course=_text(raw, "course") or "", lesson=_text(raw, "lesson") or "",
            path=_text(raw, "path") or "", sha256=(_text(raw, "sha256") or "").lower(),
            license=_text(raw, "license") or "", chapter=_text(raw, "chapter", required=False),
            title=_text(raw, "title", required=False), result=result,
        ))
    return Manifest(path=Path(path), items=items)


def save_manifest(manifest: Manifest) -> None:
    """Atomic write: a temp file in the same directory, fsync, then replace."""

    directory = manifest.path.parent
    handle, temp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(manifest.to_dict(), stream, ensure_ascii=False, indent=1, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, manifest.path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def reader_row(item: ManifestItem, *, size: int) -> dict[str, Any]:
    """The ``File`` row the LMS would hold for this upload, as the reader sees it."""

    file_name = Path(item.path).name
    return {
        "name": "PLAN-" + item.id, "file_name": file_name, "file_url": "/files/" + quote(file_name),
        "file_size": size, "is_folder": 0, "is_private": 0,
        "attached_to_doctype": "Course Lesson", "attached_to_name": item.lesson, "attached_to_field": "content",
    }


def check_item(manifest: Manifest, item: ManifestItem, *, target: str) -> list[str]:
    """Every problem with one item (empty = fine); reads the file once, writes nothing."""

    problems: list[str] = []
    if target == "library" and not item.chapter:
        problems.append("chapter is required for --target library")
    if not lms_text.is_lms_name(item.course) or not lms_text.is_lms_name(item.lesson):
        problems.append("course/lesson are not valid LMS names")
    if _SHA.fullmatch(item.sha256) is None:
        problems.append("sha256 must be 64 hex characters")
    file_path = manifest.file_path(item)
    root = manifest.path.parent.resolve()
    if root not in file_path.parents:
        problems.append("path leaves the manifest directory")
        return problems
    if media_type(item, target=target) is None:
        problems.append("extension is not a type this target takes"
                        + (" (pdf/pptx/docx/txt)" if target == "lms" else " (pdf/pptx/ppt/docx/txt)"))
    try:
        if file_path.is_symlink() or not file_path.is_file():
            problems.append("file is missing or not a regular file")
            return problems
        size = file_path.stat().st_size
        if not 1 <= size <= MAX_LMS_FILE_BYTES:
            problems.append("file size is outside 1 byte..50 MiB")
            return problems
        digest = hashlib.sha256()
        with file_path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        problems.append("file is not readable")
        return problems
    if digest.hexdigest() != item.sha256:
        problems.append("sha256 does not match the file")
    if target == "lms" and lms_text.attachment_fields(reader_row(item, size=size), max_bytes=MAX_LMS_FILE_BYTES) is None:
        problems.append("the LMS reader would not list this file")
    return problems


def media_type(item: ManifestItem, *, target: str) -> str | None:
    """The content type an item is sent with, by the target's own allow-list.

    The LMS target follows the LMS read contract; the library targets follow
    the library's upload validator (``library_api``), which also takes a
    legacy ``.ppt`` (2026-11-16).
    """

    if target == "lms":
        return LMS_FILE_CONTENT_TYPES.get(Path(item.path).suffix.lstrip(".").lower())
    return student_file_media_type(Path(item.path).name)
