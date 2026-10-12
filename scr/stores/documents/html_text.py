"""Turn an LMS ``Course Lesson`` body into deterministic, indexable plain text.

M13, plan item T9 (``LMS_LIBRARY_PLAN.md`` 2.3).  ``Course Lesson.body`` in
LMS 2.63 is markdown that may carry inline HTML, and ``Course Lesson.content``
is EditorJS JSON.  This module is the one place either becomes text; the
result is staged as ``notes.txt`` and goes through the existing ``.txt``
loader, so no new loader or parser reaches the worker.

Properties the callers rely on:

* **Pure.**  No network fetch, no file system, no settings, no clock.  Image
  ``src`` and link ``href`` attributes are never followed or even read; only
  the visible text and an image's ``alt`` survive.
* **Deterministic.**  The same body and format always give the same text, so
  ``LessonText.digest`` (SHA-256 of the UTF-8 text, which is exactly the
  ``notes.txt`` bytes) is stable and can be compared across syncs.
* **Arabic-safe.**  Only NFC is applied (never NFKC), so diacritics (tashkeel),
  Arabic-Indic digits and RTL text are kept byte for byte; only invisible
  formatting controls (bidi embeddings and isolates, LRM/RLM/ALM, zero-width
  space, BOM, soft hyphen) are removed.  ZWJ and ZWNJ stay.
* **Bounded.**  A body above ``MAX_LESSON_BODY_BYTES`` (512 KiB of UTF-8, the
  limit of the LMS read contract) is refused before any parsing, and every
  pass below is linear in the body: no regular expression can rescan a line
  from each unmatched opener, and ordered-list numbering is computed once per
  list, so a pathological body at the limit costs time proportional to its
  size, not its square (pinned by the mirror test).
* **No silent loss in markdown.**  A ``<`` that does not open a known HTML
  tag or comment (``VA <CF``, ``IOP<21``, ``a<b``) is text, not the start of a
  tag that swallows the rest of the body; fenced and inline code is text too,
  and an autolink ``<https://...>`` keeps its URL.
* **Every lesson is indexed** (decision of 2026-10-12, overriding the 200-char
  threshold of plan ق5): ``build_lesson_notes_file`` returns ``None`` only
  when nothing visible is left, and a non-empty text of any length is staged.

There is no ``markdown`` package in ``requirements-api.txt`` and this module
deliberately adds none: the markdown syntax is removed conservatively, line by
line, after the embedded HTML has been reduced by the same BeautifulSoup
``html.parser`` that ``safe_web.py`` uses.

Slice: ``library`` (``test/inventory/non_rag_inventory.py`` ``MODULE_BY_PREFIX``),
beside ``extraction.py``.  It is lesson-content logic consumed by the library
(the LMS sync worker and ``library_api``), not technical infrastructure, and
its only imports are the standard library and ``bs4``.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, get_args

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from bs4.element import CData, Declaration, Doctype, ProcessingInstruction

__all__ = [
    "LESSON_NOTES_CONTENT_TYPE",
    "LESSON_NOTES_FILENAME",
    "LESSON_SOURCE_MEDIA_TYPES",
    "LESSON_TEXT_VERSION",
    "MAX_LESSON_BODY_BYTES",
    "LessonBodyFormat",
    "LessonBodyRejected",
    "LessonNotesFile",
    "LessonText",
    "build_lesson_notes_file",
    "lesson_body_to_text",
]

LessonBodyFormat = Literal["markdown", "html", "editorjs_text"]

#: Bumped whenever the produced text can change for the same input.
LESSON_TEXT_VERSION = "lms-lesson-text-v1"
#: The LMS read contract's body bound (plan T2: "the body <= 512KB").
MAX_LESSON_BODY_BYTES = 512 * 1024
#: What ``library_api.stage_file`` accepts for a ``.txt`` original.
LESSON_NOTES_FILENAME = "notes.txt"
LESSON_NOTES_CONTENT_TYPE = "text/plain"
#: The media type the lesson body had at the source, kept for provenance only.
LESSON_SOURCE_MEDIA_TYPES: dict[str, str] = {
    "markdown": "text/markdown",
    "html": "text/html",
    "editorjs_text": "application/json",
}

#: A bare URL longer than this is dropped from the text; a short one
#: (``who.int/eye``) can carry meaning and stays.
MAX_KEPT_URL_CHARS = 48
_MAX_EDITORJS_DEPTH = 16


class LessonBodyRejected(ValueError):
    """The body violates the lesson-text contract.

    ``code`` is a closed vocabulary; neither the message nor the code ever
    carries any part of the body.
    """

    _SAFE_CODES = frozenset({
        "lesson_body_too_large",
        "lesson_body_not_text",
        "lesson_body_format_unsupported",
        "lesson_body_invalid_editorjs",
    })

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code if code in self._SAFE_CODES else "lesson_body_not_text"


@dataclass(frozen=True, slots=True)
class LessonText:
    text: str
    #: SHA-256 hex of ``text.encode("utf-8")`` -- equal to the digest
    #: ``library_api.stage_file`` computes over the staged ``notes.txt``.
    digest: str
    #: Unicode code points in ``text``.
    char_count: int

    @property
    def is_empty(self) -> bool:
        return self.char_count == 0


@dataclass(frozen=True, slots=True)
class LessonNotesFile:
    """The ``notes.txt`` original to stage for one lesson body."""

    filename: str
    content: bytes
    content_type: str
    #: ``text/markdown``, ``text/html`` or ``application/json`` (EditorJS),
    #: for provenance only; the staged original is always UTF-8 ``text/plain``.
    source_media_type: str
    lesson_text: LessonText


def lesson_body_to_text(body: str, body_format: LessonBodyFormat) -> LessonText:
    """Reduce a lesson body to normalized plain text (possibly empty)."""

    if body_format not in get_args(LessonBodyFormat):
        raise LessonBodyRejected("lesson body format is unsupported", code="lesson_body_format_unsupported")
    if not isinstance(body, str):
        raise LessonBodyRejected("lesson body is not text", code="lesson_body_not_text")
    try:
        size = len(body.encode("utf-8"))
    except UnicodeEncodeError as error:  # lone surrogates
        raise LessonBodyRejected("lesson body is not text", code="lesson_body_not_text") from error
    if size > MAX_LESSON_BODY_BYTES:
        raise LessonBodyRejected("lesson body exceeds the size limit", code="lesson_body_too_large")

    body = body.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    if body_format == "editorjs_text":
        text = _html_to_text(_editorjs_to_html(body), keep_source_newlines=False)
    elif body_format == "html":
        text = _html_to_text(body, keep_source_newlines=False)
    else:
        text = _strip_markdown(_html_to_text(_protect_markdown_text(body), keep_source_newlines=True))
    text = _normalize(text)
    data = text.encode("utf-8")
    return LessonText(text=text, digest=sha256(data).hexdigest(), char_count=len(text))


def build_lesson_notes_file(body: str, body_format: LessonBodyFormat) -> LessonNotesFile | None:
    """Build the ``notes.txt`` to stage, or ``None`` when nothing is left.

    ``None`` is the only "do not index" answer: a body that is empty, or
    holds only markup, scripts or images without ``alt``.  Any visible text,
    however short, is staged.
    """

    lesson_text = lesson_body_to_text(body, body_format)
    if lesson_text.is_empty:
        return None
    return LessonNotesFile(
        filename=LESSON_NOTES_FILENAME,
        content=lesson_text.text.encode("utf-8"),
        content_type=LESSON_NOTES_CONTENT_TYPE,
        source_media_type=LESSON_SOURCE_MEDIA_TYPES[body_format],
        lesson_text=lesson_text,
    )


# --------------------------------------------------------------------------
# HTML

_DROPPED_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "noscript", "template",
    "svg", "math", "canvas", "video", "audio", "source", "track", "head",
    "title", "meta", "link", "base", "form", "input", "button", "select",
    "textarea", "frame", "frameset", "applet", "param",
})
_PARAGRAPH_TAGS = frozenset({
    "p", "div", "section", "article", "main", "header", "footer", "aside",
    "nav", "blockquote", "figure", "figcaption", "pre", "address", "details",
    "summary", "ul", "ol", "dl", "table", "thead", "tbody", "tfoot",
    "caption", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "body", "html",
})
_LINE_TAGS = frozenset({"li", "tr", "dt", "dd"})
_CELL_TAGS = frozenset({"td", "th"})
_SKIPPED_NODES = (Comment, CData, Declaration, Doctype, ProcessingInstruction)
_INLINE_WHITESPACE = re.compile(r"[^\S\n]+")
_CELL_SEPARATOR = " | "
_ANY_WHITESPACE = re.compile(r"\s+")


def _html_to_text(markup: str, *, keep_source_newlines: bool) -> str:
    """Walk the parsed tree iteratively, so no nesting depth can recurse.

    Block boundaries are requested as a break level (1 = new line, 2 = blank
    line) and written only before the next text, so adjacent boundaries
    (``</li><li>``) collapse to the larger one instead of adding up.
    """

    soup = BeautifulSoup(markup, "html.parser")
    out: list[str] = []
    pending_break = 0
    # A list marker or a cell separator is written only before the first
    # visible text it belongs to, so an empty list item writes no lone "-"
    # and an empty first cell writes no leading "|".
    pending_prefix = ""
    # One flag per open table row: has the row written visible text yet?
    rows: list[bool] = []
    ordinals: dict[int, dict[int, int]] = {}

    def emit(value: str) -> None:
        nonlocal pending_break, pending_prefix
        if not value:
            return
        visible = bool(value.strip())
        if pending_break and not visible and "\n" not in value:
            return  # source indentation next to a block boundary means nothing
        if pending_break and out:
            out.append("\n" * pending_break)
            if pending_prefix == _CELL_SEPARATOR:
                pending_prefix = ""  # a separator never opens a line
        pending_break = 0
        if visible:
            if pending_prefix:
                out.append(pending_prefix)
                pending_prefix = ""
            if rows:
                rows[-1] = True
        out.append(value)

    def request_break(level: int) -> None:
        nonlocal pending_break
        pending_break = max(pending_break, level)

    # (node, entering, inside <pre>, inside a list item or table row)
    stack: list[tuple[object, bool, bool, bool]] = [
        (child, True, False, False) for child in reversed(list(soup.children))
    ]
    while stack:
        node, entering, in_pre, in_item = stack.pop()
        if isinstance(node, NavigableString):
            if isinstance(node, _SKIPPED_NODES):
                continue
            value = str(node)
            if not in_pre:
                pattern = _INLINE_WHITESPACE if keep_source_newlines else _ANY_WHITESPACE
                value = pattern.sub(" ", value)
            emit(value)
            continue
        if not isinstance(node, Tag):
            continue
        name = (node.name or "").lower()
        if name in _DROPPED_TAGS:
            continue
        # A list nested in a list item continues the outer list line by line.
        block_level = 1 if in_item else 2
        if not entering:
            if name in _PARAGRAPH_TAGS:
                request_break(block_level)
            elif name in _LINE_TAGS:
                request_break(1)
            if name == "li" and pending_prefix != _CELL_SEPARATOR:
                pending_prefix = ""  # an item with no visible text writes nothing
            if name == "tr" and rows:
                had_text = rows.pop()
                if had_text and rows:
                    rows[-1] = True  # a table nested in a cell is that cell's text
            continue
        if name == "br":
            emit("\n")
            continue
        if name == "img":
            alt = node.get("alt")
            if isinstance(alt, str) and alt.strip():
                emit(f" {_ANY_WHITESPACE.sub(' ', alt).strip()} ")
            continue
        if name in _PARAGRAPH_TAGS:
            request_break(block_level)
        elif name in _LINE_TAGS:
            request_break(1)
            if name == "li":
                pending_prefix = _list_marker(node, ordinals)
            elif name == "tr":
                rows.append(False)
        elif name in _CELL_TAGS:
            pending_prefix = _CELL_SEPARATOR if rows and rows[-1] else ""
        child_pre = in_pre or name == "pre"
        child_item = in_item or name in _LINE_TAGS
        stack.append((node, False, in_pre, in_item))
        stack.extend((child, True, child_pre, child_item) for child in reversed(list(node.children)))
    return "".join(out)


def _list_marker(item: Tag, ordinals: dict[int, dict[int, int]]) -> str:
    """``N. `` inside an ``<ol>``, ``- `` otherwise.

    The positions of one list's items are computed once, on its first item,
    and kept in ``ordinals`` (keyed by ``id``, valid while the tree lives), so
    numbering is linear in the list, not quadratic.
    """

    parent = item.parent
    if isinstance(parent, Tag) and (parent.name or "").lower() == "ol":
        positions = ordinals.get(id(parent))
        if positions is None:
            positions = {
                id(child): index
                for index, child in enumerate(parent.find_all("li", recursive=False), start=1)
            }
            ordinals[id(parent)] = positions
        position = positions.get(id(item), 1)
        start = parent.get("start")
        if isinstance(start, str) and start.strip().isdigit() and len(start.strip()) <= 6:
            position += int(start.strip()) - 1
        return f"{position}. "
    return "- "


# --------------------------------------------------------------------------
# Markdown (no markdown package; conservative, line by line)

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_ATX_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s+|$)(.*?)(?:\s+#+)?\s*$")
_SETEXT_UNDERLINE = re.compile(r"^\s{0,3}(?:=+|-+)\s*$")
_THEMATIC_BREAK = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_BLOCKQUOTE = re.compile(r"^\s{0,3}(?:>\s?)+")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(?:\[[ xX]\]\s+)?")
_ORDERED = re.compile(r"^(\s*)(\d{1,9})[.)]\s+")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_REFERENCE_DEFINITION = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*\S+.*$")
# Every inline pattern below is linear: a repeated class excludes the
# pattern's own closing delimiter (and the next opener), so a scan from an
# unmatched opener stops at the next delimiter instead of the end of the line.
# The cost is that a delimiter cannot nest inside its own span
# (``[a [b] c](u)``, ``**a **b** c**``), which lessons do not need.
_LINK_TEXT = r"[^\[\]\n]"
_LINK_TARGET = r"\((?:[^()\n]|\([^()\n]*\))*\)"
_IMAGE = re.compile(rf"!\[({_LINK_TEXT}*)\]{_LINK_TARGET}|!\[({_LINK_TEXT}*)\]\[{_LINK_TEXT}*\]")
_LINK = re.compile(rf"\[({_LINK_TEXT}+)\]{_LINK_TARGET}|\[({_LINK_TEXT}+)\]\[{_LINK_TEXT}*\]")
_STRONG = re.compile(r"\*\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*\*|__(?=[^\s_])([^_\n]+?)(?<=[^\s_])__")
_EMPHASIS_STAR = re.compile(r"(?<![\*\w])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\*\w])")
_EMPHASIS_UNDERSCORE = re.compile(r"(?<![_\w])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![_\w])")
_STRIKE = re.compile(r"~~(?=[^\s~])([^~\n]+?)(?<=[^\s~])~~")
_INLINE_CODE = re.compile(r"(?<!`)(`+)([^`\n]+)\1(?!`)")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>~])")
_PLACEHOLDER = re.compile(r"\x00([ce])(\d+)\x00")

# Raw HTML a markdown lesson may embed.  A ``<`` that does not open one of
# these tags (or a comment, or an autolink) is escaped before the HTML parse,
# because ``html.parser`` reads ``<CF at 1m ...`` as an unterminated tag and
# drops everything after it.  The names are the walker's own sets plus the
# common inline elements; an unknown name is text.
_MARKDOWN_HTML_TAGS = frozenset({
    "a", "abbr", "area", "b", "bdi", "bdo", "big", "center", "cite", "code",
    "col", "colgroup", "data", "del", "dfn", "em", "fieldset", "font", "i",
    "img", "ins", "kbd", "label", "legend", "map", "mark", "picture", "q",
    "rp", "rt", "ruby", "s", "samp", "small", "span", "strike", "strong",
    "sub", "sup", "time", "tt", "u", "var", "wbr", "br",
}) | _DROPPED_TAGS | _PARAGRAPH_TAGS | _LINE_TAGS | _CELL_TAGS
_TAG_NAMES = "|".join(sorted(_MARKDOWN_HTML_TAGS, key=lambda name: (-len(name), name)))
# ``[^<>]*`` stops at the next ``<``, so each lookahead is bounded by the gap
# to the next ``<`` and the pass stays linear.
_RAW_TAG = re.compile(rf"/?(?:{_TAG_NAMES})(?:[\s/][^<>]*)?>", re.IGNORECASE)
_AUTOLINK = re.compile(r"<((?:https?|ftp)://[^\s<>]*|mailto:[^\s<>]+|[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+)>", re.IGNORECASE)
_BARE_LT = re.compile(r"\\<|<")


def _protect_markdown_text(body: str) -> str:
    """Escape what ``html.parser`` would misread in a markdown body.

    Fenced code is escaped whole; inline code spans are escaped whole; an
    autolink becomes its bare address; a markdown-escaped ``\\<`` stays an
    escaped ``<``; any other ``<`` is kept only when a known tag or a closed
    comment starts there.
    """

    lines: list[str] = []
    fence: str | None = None
    for raw in body.split("\n"):
        match = _FENCE.match(raw)
        if fence is not None:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
                fence = None
            lines.append(html.escape(raw, quote=False))
            continue
        if match:
            fence = match.group(1)
            lines.append(html.escape(raw, quote=False))
            continue
        lines.append(_protect_markdown_line(raw))
    return "\n".join(lines)


def _protect_markdown_line(line: str) -> str:
    parts: list[str] = []
    cursor = 0
    for code in _INLINE_CODE.finditer(line):
        parts.append(_escape_stray_lt(line[cursor:code.start()]))
        parts.append(html.escape(code.group(0), quote=False))
        cursor = code.end()
    parts.append(_escape_stray_lt(line[cursor:]))
    return "".join(parts)


def _escape_stray_lt(text: str) -> str:
    if "<" not in text:
        return text
    text = _AUTOLINK.sub(lambda m: html.escape(m.group(1), quote=False), text)
    # One search, not one per ``<!--``: a comment is closed iff some ``-->``
    # starts after its opener, i.e. iff the last one does.
    last_comment_close = text.rfind("-->")

    def keep_or_escape(match: re.Match[str]) -> str:
        if match.group(0) != "<":
            return "\\&lt;"  # markdown ``\<``: a literal ``<``
        start = match.end()
        if _RAW_TAG.match(text, start):
            return "<"
        # A comment is kept only when it is closed; html.parser would drop
        # everything after an unterminated ``<!--``.
        if text.startswith("!--", start) and last_comment_close >= start + 3:
            return "<"
        return "&lt;"

    return _BARE_LT.sub(keep_or_escape, text)


def _strip_markdown(text: str) -> str:
    lines: list[str] = []
    fence: str | None = None
    previous_had_text = False
    for raw in text.split("\n"):
        match = _FENCE.match(raw)
        if fence is not None:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
                fence = None
                lines.append("")
            else:
                lines.append(raw)
            previous_had_text = False
            continue
        if match:
            fence = match.group(1)
            lines.append("")
            previous_had_text = False
            continue
        line = raw
        if _THEMATIC_BREAK.match(line) or _REFERENCE_DEFINITION.match(line):
            lines.append("")
            previous_had_text = False
            continue
        if previous_had_text and _SETEXT_UNDERLINE.match(line):
            lines.append("")
            previous_had_text = False
            continue
        line = _BLOCKQUOTE.sub("", line)
        heading = _ATX_HEADING.match(line)
        if heading:
            line = heading.group(1)
        if _TABLE_SEPARATOR.match(line) and "-" in line and ("|" in line or line.strip().startswith(":")):
            continue
        if line.strip().startswith("|") or line.strip().endswith("|"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            line = " | ".join(cell for cell in cells if cell)
        line = _BULLET.sub(r"\1- ", line)
        line = _ORDERED.sub(r"\1\2. ", line)
        line = _inline_markdown(line)
        lines.append(line)
        previous_had_text = bool(line.strip())
    return "\n".join(lines)


def _inline_markdown(line: str) -> str:
    # NUL never survives into this point (``lesson_body_to_text`` removes it
    # from the body), so ``\x00c<n>\x00`` / ``\x00e<n>\x00`` are unambiguous.
    kept: dict[str, list[str]] = {"c": [], "e": []}

    def keep(kind: str, value: str) -> str:
        kept[kind].append(value)
        return f"\x00{kind}{len(kept[kind]) - 1}\x00"

    line = _INLINE_CODE.sub(lambda m: keep("c", m.group(2).strip()), line)
    # Escapes are taken out before emphasis, so ``\\*x\\*`` stays ``*x*``.
    line = _ESCAPE.sub(lambda m: keep("e", m.group(1)), line)
    line = _IMAGE.sub(lambda m: f" {(m.group(1) or m.group(2) or '').strip()} ", line)
    line = _LINK.sub(lambda m: m.group(1) or m.group(2) or "", line)
    for _ in range(3):  # nested emphasis such as ***x***
        before = line
        line = _STRONG.sub(lambda m: m.group(1) or m.group(2), line)
        line = _STRIKE.sub(r"\1", line)
        line = _EMPHASIS_STAR.sub(r"\1", line)
        line = _EMPHASIS_UNDERSCORE.sub(r"\1", line)
        if line == before:
            break

    def restore(match: re.Match[str]) -> str:
        values = kept[match.group(1)]
        index = int(match.group(2))
        return values[index] if index < len(values) else ""

    return _PLACEHOLDER.sub(restore, line)


# --------------------------------------------------------------------------
# EditorJS


def _editorjs_to_html(body: str) -> str:
    """Render the known EditorJS blocks, in order, as HTML for the walker.

    Block text in EditorJS is already inline HTML (``<b>``, ``<a>`` ...), so
    it is passed through; ``code`` is escaped.  Unknown block types are
    skipped, never guessed at.
    """

    if not body.strip():
        return ""
    try:
        document = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise LessonBodyRejected("lesson EditorJS content is invalid", code="lesson_body_invalid_editorjs") from error
    if isinstance(document, list):
        blocks = document
    elif isinstance(document, dict):
        blocks = document.get("blocks", [])
    else:
        raise LessonBodyRejected("lesson EditorJS content is invalid", code="lesson_body_invalid_editorjs")
    if not isinstance(blocks, list):
        raise LessonBodyRejected("lesson EditorJS content is invalid", code="lesson_body_invalid_editorjs")
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("data"), dict):
            continue
        kind, data = block.get("type"), block["data"]
        if kind == "paragraph":
            parts.append(f"<p>{_s(data.get('text'))}</p>")
        elif kind == "header":
            level = data.get("level")
            level = level if isinstance(level, int) and 1 <= level <= 6 else 2
            parts.append(f"<h{level}>{_s(data.get('text'))}</h{level}>")
        elif kind in {"list", "nestedList", "nestedlist"}:
            parts.append(_editorjs_list(data.get("items"), data.get("style"), depth=0))
        elif kind == "checklist":
            items = data.get("items") if isinstance(data.get("items"), list) else []
            parts.append("<ul>" + "".join(
                f"<li>{_s(item.get('text'))}</li>" for item in items if isinstance(item, dict)
            ) + "</ul>")
        elif kind == "quote":
            parts.append(f"<blockquote><p>{_s(data.get('text'))}</p><p>{_s(data.get('caption'))}</p></blockquote>")
        elif kind == "table":
            rows = data.get("content") if isinstance(data.get("content"), list) else []
            parts.append("<table>" + "".join(
                "<tr>" + "".join(f"<td>{_cell(cell)}</td>" for cell in row) + "</tr>"
                for row in rows if isinstance(row, list)
            ) + "</table>")
        elif kind == "code":
            parts.append(f"<pre>{html.escape(_s(data.get('code')))}</pre>")
        elif kind == "warning":
            parts.append(f"<p>{_s(data.get('title'))}</p><p>{_s(data.get('message'))}</p>")
        elif kind in {"image", "embed", "attaches", "upload"}:
            parts.append(f"<p>{_s(data.get('caption'))}</p>")
        elif kind == "raw":
            parts.append(f"<div>{_s(data.get('html'))}</div>")
    return "".join(parts)


def _editorjs_list(items: object, style: object, *, depth: int) -> str:
    if not isinstance(items, list) or depth > _MAX_EDITORJS_DEPTH:
        return ""
    tag = "ol" if style == "ordered" else "ul"
    rendered: list[str] = []
    for item in items:
        if isinstance(item, str):
            rendered.append(f"<li>{item}</li>")
        elif isinstance(item, dict):
            nested = _editorjs_list(item.get("items"), style, depth=depth + 1)
            text = item.get("content") if isinstance(item.get("content"), str) else item.get("text")
            rendered.append(f"<li>{_s(text)}{nested}</li>")
    return f"<{tag}>{''.join(rendered)}</{tag}>"


def _s(value: object) -> str:
    return value if isinstance(value, str) else ""


def _cell(value: object) -> str:
    """A table cell: its inline HTML, or a number written as text."""

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return html.escape(str(value), quote=False)
    return _s(value)


# --------------------------------------------------------------------------
# Final normalization

#: Invisible formatting controls: bidi embeddings/overrides/isolates,
#: LRM/RLM/ALM, zero-width space, word joiner, BOM, soft hyphen.  ZWJ/ZWNJ
#: (U+200D/U+200C) shape Arabic-script text and are kept.
_INVISIBLE = re.compile("[\u00ad\u061c\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# ASCII only (RFC 3986 characters plus ``%``): a URL glued to Arabic text
# ends where the Arabic starts, so dropping a long URL never takes a word.
_URL = re.compile(r"(?:https?://|www\.)[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+", re.IGNORECASE)
_BLANK_RUN = re.compile(r"\n{3,}")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = _INVISIBLE.sub("", text)
    text = text.replace("\t", " ").replace("\u00a0", " ")
    text = _CONTROL.sub("", text)
    text = _URL.sub(lambda m: m.group(0) if len(m.group(0)) <= MAX_KEPT_URL_CHARS else "", text)
    lines = [_INLINE_WHITESPACE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines).strip()
    return _BLANK_RUN.sub("\n\n", text)
