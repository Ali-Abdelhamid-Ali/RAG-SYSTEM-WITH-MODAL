"""Pure LMS shaping rules of the REST LMS reader (review-fix-a, 2026-11-01).

The deleted bridge (``raven_chat_bridge/lms_read.py``, archived under
``.cache/deleted-archive-20261005/bridge-removal-20261029/``) decided inside
the bench what a student sees of a lesson.  ``FrappeRestLmsReader`` now reads
the same documents over REST, so the same rules live here, unchanged and
without I/O:

* ``lesson_body`` -- ``content`` (EditorJS) whenever it has blocks, else the
  legacy ``body``: the field the student sees, never both.
* ``linked_file_urls`` -- the ``/files``/``/private/files`` links of the
  displayed field and its EditorJS ``upload`` blocks.
* ``is_student_file`` / ``attachment_fields`` -- the LMS's own rule for an
  attached ``File``: a Desk sidebar attachment (no ``attached_to_field``) or
  one on an instructor field is never the student's, and a private Raven chat
  upload is never republished; only pdf, pptx, docx and txt are listed,
  judged on both ``file_name`` and ``file_url``.
* ``node_digest`` -- the bridge's SHA-256 over a node's own fields, so an
  unchanged node keeps its digest and is not re-imported.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from html import unescape
from typing import Any
from urllib.parse import unquote

from scr.integrations.lms_contract import (
    LMS_FILE_CONTENT_TYPES,
    MAX_LMS_FILE_NAME_LENGTH,
    MAX_LMS_NAME_LENGTH,
    MAX_LMS_SORT_ORDER,
    MAX_LMS_TITLE_LENGTH,
)

__all__ = [
    "STUDENT_ATTACHMENT_FIELDS",
    "attachment_fields",
    "is_lms_name",
    "is_student_file",
    "lesson_body",
    "linked_file_urls",
    "lms_title",
    "node_digest",
    "rfc3339",
    "sort_order",
]

#: ``Course Lesson`` fields a student reads; never ``instructor_content`` or
#: ``instructor_notes`` (``lms/lms/permissions.py`` ``INSTRUCTOR_FIELDS``).
STUDENT_ATTACHMENT_FIELDS: tuple[str, ...] = ("content", "body")

_CONTROL = r"\x00-\x1f\x7f-\x9f­​-‏‪-‮⁠-⁤⁦-⁩﻿"
_TEXT_PATTERN = re.compile(rf"[^\s{_CONTROL}](?:[^{_CONTROL}]*[^\s{_CONTROL}])?")
_FILE_NAME_PATTERN = re.compile(rf"[^\s{_CONTROL}/\\](?:[^{_CONTROL}/\\]*[^\s{_CONTROL}/\\])?")
_FILE_URL = re.compile(r"(?<![\w.~%-])(/(?:private/)?files/[^\s\"'<>\[\]{}\\|^`]+)")
_QUOTED_FILE_URL = re.compile(r"[\"'](/(?:private/)?files/[^\"'<>\n]+)[\"']")
_HTML_BODY = re.compile(r"^\s*<(?:p|div|h[1-6]|ul|ol|table|section|article|span|br|figure|blockquote)\b", re.IGNORECASE)
_HIDDEN_TAG = re.compile(r"<(/?)(script|style|iframe|noscript|template|object)\b", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_MAX_LIST_DEPTH = 16
_MAX_STRING_DEPTH = 32


def is_lms_name(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= MAX_LMS_NAME_LENGTH and _TEXT_PATTERN.fullmatch(value) is not None


def lms_title(value: Any, *, fallback: str) -> str:
    """The node's title, cleaned and bounded; its name when nothing is left."""

    text = value if isinstance(value, str) else ""
    text = re.sub(f"[{_CONTROL}]", "", text).strip()[:MAX_LMS_TITLE_LENGTH].strip()
    if not text or _TEXT_PATTERN.fullmatch(text) is None:
        return fallback
    return text


def sort_order(value: Any) -> int | None:
    """A reference row's ``idx``, or ``None`` when it is not a bounded integer."""

    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_LMS_SORT_ORDER:
        return None
    return value


def rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def node_digest(node: dict[str, Any]) -> str:
    """The bridge's digest: every field, or only what the API acts on for an unpublished course."""

    digested = node
    if node.get("published") is False:
        digested = {key: node[key] for key in ("doctype", "name", "kind", "published")}
    canonical = json.dumps(digested, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# -- the lesson body -----------------------------------------------------------


def lesson_body(content: Any, body: Any) -> tuple[str, str]:
    """``(body_format, text)`` the way the LMS renders the lesson (module docstring)."""

    blocks = _editorjs_blocks(content)
    if blocks:
        return "editorjs_text", _editorjs_text(blocks)
    if not isinstance(body, str) or not body.strip():
        return "markdown", ""
    return ("html" if _HTML_BODY.match(body) else "markdown"), body


def _editorjs_blocks(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    blocks = data.get("blocks") if isinstance(data, dict) else None
    if not isinstance(blocks, list):
        return []
    return [block for block in blocks if isinstance(block, dict) and isinstance(block.get("data", {}), dict)]


def _editorjs_text(blocks: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for block in blocks:
        kind = block.get("type")
        data = block.get("data") if isinstance(block.get("data"), dict) else {}
        if kind in {"paragraph", "header"}:
            parts.append(_inline_text(data.get("text")))
        elif kind == "list":
            parts.append("\n".join(_list_lines(data.get("items"), depth=0)))
        elif kind == "table":
            rows = data.get("content") if isinstance(data.get("content"), list) else []
            parts.append("\n".join(" | ".join(_inline_text(cell) for cell in row) for row in rows if isinstance(row, list)))
        elif kind == "markdown":
            parts.append(data.get("text") if isinstance(data.get("text"), str) else "")
        elif kind == "codeBox":
            parts.append(data.get("code") if isinstance(data.get("code"), str) else "")
        # image, embed, upload, quiz, assignment, program: no student text.
    return "\n\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())


def _list_lines(items: Any, *, depth: int) -> list[str]:
    lines: list[str] = []
    if not isinstance(items, list) or depth > _MAX_LIST_DEPTH:
        return lines
    for item in items:
        content, children = (item.get("content"), item.get("items")) if isinstance(item, dict) else (item, None)
        text = _inline_text(content)
        if text:
            lines.append(f"{'  ' * depth}- {text}")
        lines.extend(_list_lines(children, depth=depth + 1))
    return lines


def _drop_hidden_elements(text: str) -> str:
    """Drop ``script``/``style``/``iframe``/... elements with their content (the bridge's rule)."""

    last_closer: dict[str, int] = {}
    for match in _HIDDEN_TAG.finditer(text):
        if match.group(1):
            last_closer[match.group(2).lower()] = match.start()
    kept: list[str] = []
    position = 0
    open_name: str | None = None
    depth = 0
    for match in _HIDDEN_TAG.finditer(text):
        if match.start() < position:
            continue
        end = text.find(">", match.end())
        if end == -1:
            if open_name is None:
                kept.append(text[position:match.start()])
            return "".join(kept)
        closing, name = bool(match.group(1)), match.group(2).lower()
        opener = not closing and (text[end - 1] != "/" or last_closer.get(name, -1) > end)
        if open_name is None:
            kept.append(text[position:match.start()])
            if opener:
                open_name, depth = name, 1
        elif name == open_name:
            depth += 1 if opener else -1 if closing else 0
            if depth == 0:
                open_name = None
        position = end + 1
    if open_name is None:
        kept.append(text[position:])
    return "".join(kept)


def _inline_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text, previous = value, None
    while text != previous:
        previous = text
        text = _drop_hidden_elements(_HTML_COMMENT.sub("", text))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    return unescape(text).strip()


# -- attachments ---------------------------------------------------------------


def linked_file_urls(content: Any, body: Any) -> set[str]:
    """Local file URLs behind ``upload`` blocks and links in the displayed field only."""

    urls: set[str] = set()
    blocks = _editorjs_blocks(content)
    if blocks:
        for block in blocks:
            data = block.get("data") if isinstance(block.get("data"), dict) else {}
            if block.get("type") == "upload" and isinstance(data.get("file_url"), str):
                urls.add(data["file_url"])
        for text in _strings(blocks, depth=0):
            urls.update(_file_urls(text))
    else:
        urls.update(_file_urls(body))
    variants: set[str] = set()
    for url in urls:
        for variant in (url, unquote(url), unescape(url)):
            if _is_local_file_url(variant):
                variants.add(variant)
    return variants


def _strings(value: Any, *, depth: int):
    if depth > _MAX_STRING_DEPTH:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth=depth + 1)


def _file_urls(text: Any) -> set[str]:
    if not isinstance(text, str) or not text:
        return set()
    found: set[str] = set()
    for source in {text, unescape(text)}:
        found.update(match.strip() for match in _QUOTED_FILE_URL.findall(source))
        for match in _FILE_URL.findall(source):
            url = match.rstrip(".,;:!?")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1].rstrip(".,;:!?")
            found.add(url)
    return {url for url in found if url}


def _is_local_file_url(url: str) -> bool:
    return url.startswith("/files/") or url.startswith("/private/files/")


def _flag(value: Any) -> bool:
    return value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1)


def _is_private_raven_file(row: dict[str, Any]) -> bool:
    return row.get("attached_to_doctype") == "Raven Message" and (
        row.get("is_private") in (1, True) or str(row.get("file_url", "")).startswith("/private/files/")
    )


def is_student_file(row: dict[str, Any]) -> bool:
    """Whether a ``File`` row may be a student's attachment (the LMS's fail-closed rule)."""

    if _is_private_raven_file(row):
        return False
    if row.get("attached_to_doctype") != "Course Lesson":
        return True
    field = row.get("attached_to_field")
    return bool(field) and field in STUDENT_ATTACHMENT_FIELDS


def _extension(name: str) -> str:
    stem, dot, extension = name.rpartition(".")
    return extension.lower() if dot and stem else ""


def _file_name(value: Any, url: str) -> str | None:
    for candidate in (value, unquote(url).rsplit("/", 1)[-1]):
        if (
            isinstance(candidate, str)
            and len(candidate) <= MAX_LMS_FILE_NAME_LENGTH
            and _FILE_NAME_PATTERN.fullmatch(candidate) is not None
        ):
            return candidate if _extension(candidate) in LMS_FILE_CONTENT_TYPES else None
    return None


def attachment_fields(row: dict[str, Any], *, max_bytes: int) -> tuple[str, str, str, int] | None:
    """``(file, file_name, content_type, size)`` of an indexable attachment, else ``None``."""

    url = row.get("file_url")
    if not is_student_file(row) or _flag(row.get("is_folder")) or not isinstance(url, str) or not _is_local_file_url(url):
        return None
    name = row.get("name")
    if not is_lms_name(name):
        return None
    file_name = _file_name(row.get("file_name"), url)
    if file_name is None:
        return None
    extension = _extension(unquote(url).rsplit("/", 1)[-1])
    if extension not in LMS_FILE_CONTENT_TYPES or _extension(file_name) != extension:
        return None
    size = row.get("file_size")
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= max_bytes:
        return None
    return name, file_name, LMS_FILE_CONTENT_TYPES[extension], size
