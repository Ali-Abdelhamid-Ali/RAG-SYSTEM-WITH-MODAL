"""Bounded local document extraction helpers.

The helpers here intentionally extract text only.  They do not classify images
or make medical inferences.  OCR is opt-in at runtime and fails explicitly if
the local engine, renderer, or configured language data is unavailable.
"""

from __future__ import annotations

import os
import re
import selectors
import signal
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import zlib
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Mapping
from zipfile import BadZipFile, ZipFile

from langchain_core.documents import Document

from scr.helper import MAX_DOCUMENT_SOURCE_BYTES, MAX_EXTRACTED_CHARACTERS, MAX_PDF_PAGES

from .legacy_ppt import LegacyPptRejected, read_legacy_ppt
from .slide_image_ocr import SlideImageOcrSettings, confident_text, ocr_languages, png_for_ocr


MAX_OFFICE_ARCHIVE_MEMBERS = 2_000
MAX_OFFICE_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_OFFICE_COMPRESSION_RATIO = 100
MAX_OCR_PAGE_PIXELS = 20_000_000
MAX_OCR_RENDERED_BYTES = 50 * 1024 * 1024
OCR_COMMAND_TIMEOUT_SECONDS = 60
try:
    OCR_DOCUMENT_TIMEOUT_SECONDS = int(os.getenv("RAG_OCR_DOCUMENT_TIMEOUT_SECONDS", "300"))
except ValueError as error:  # pragma: no cover - import-time settings validation
    raise RuntimeError("RAG_OCR_DOCUMENT_TIMEOUT_SECONDS must be an integer") from error
if not 1 <= OCR_DOCUMENT_TIMEOUT_SECONDS <= 600:
    raise RuntimeError("RAG_OCR_DOCUMENT_TIMEOUT_SECONDS must be 1..600")
#: A PDF page with no text layer whose OCR finds no confident words (a photo
#: or a diagram): ``skip`` leaves it out and the file is read (2026-11-16,
#: owner: lecture PDFs are full of such pages); ``reject`` refuses the file.
PDF_PICTURE_PAGES = os.getenv("RAG_PDF_PICTURE_PAGES", "skip").strip().lower()
if PDF_PICTURE_PAGES not in ("skip", "reject"):
    raise RuntimeError("RAG_PDF_PICTURE_PAGES must be skip or reject")
MAX_PPTX_SHAPE_NODES = 10_000
MAX_PPTX_GROUP_DEPTH = 20
#: ``MSO_SHAPE_TYPE`` values counted as shown-but-unread: chart, embedded and
#: linked OLE object, media, SmartArt diagram.
_PPTX_COUNTED_VISUALS = frozenset({3, 7, 10, 16, 21})
#: Policy tag of the presentation loaders (2026-11-16): slide text, speaker
#: notes and OCR of slide pictures.
PRESENTATION_EXTRACTION_POLICY = "presentation-ocr-v1"


class DocumentExtractionUnavailable(RuntimeError):
    """A deployment capability is absent; a worker may retry after repair."""


class DocumentExtractionRejected(ValueError):
    """An input violates a deterministic parser/resource contract."""

    _SAFE_CODES = frozenset({
        "extraction_rejected",
        "extraction_invalid_document",
        "extraction_unsupported_content",
        "extraction_resource_limit",
        "extraction_timeout",
        "extraction_quality_uncertain",
        # M13 T12 (decision ق-K): an LMS file whose readable text, after its
        # unreadable pages were left out, is below the file threshold.
        "extraction_needs_review",
    })

    def __init__(self, message: str, *, code: str = "extraction_rejected") -> None:
        super().__init__(message)
        # Worker status is user-visible. Preserve a finite classification, not
        # a parser exception, path, command, or source content.
        self.code = code if code in self._SAFE_CODES else "extraction_rejected"
        #: Pages a tolerant (LMS) extraction left out before it gave up:
        #: ``(page index, reason)`` pairs from ``LMS_PAGE_SKIP_REASONS``.
        #: Never text.  Empty for every strict extraction.
        self.skipped_pages: tuple["SkippedPage", ...] = ()


def _require_regular_bounded_file(path: Path) -> None:
    try:
        stat = path.stat()
    except OSError as error:
        raise DocumentExtractionRejected("document source is unavailable", code="extraction_invalid_document") from error
    if not path.is_file() or stat.st_size <= 0:
        raise DocumentExtractionRejected("document source is invalid", code="extraction_invalid_document")
    if stat.st_size > MAX_DOCUMENT_SOURCE_BYTES:
        raise DocumentExtractionRejected("document source exceeds MAX_DOCUMENT_SOURCE_BYTES", code="extraction_resource_limit")


def _validate_office_archive(*, path: Path, document_kind: str, required_member: str) -> None:
    """Read ZIP metadata only; never extract untrusted archive paths."""

    try:
        with ZipFile(path) as archive:
            members = archive.infolist()
            names = {member.filename for member in members}
            if (
                not members
                or len(members) > MAX_OFFICE_ARCHIVE_MEMBERS
                or "[Content_Types].xml" not in names
                or required_member not in names
            ):
                raise DocumentExtractionRejected(f"{document_kind} archive structure is invalid", code="extraction_invalid_document")
            uncompressed = 0
            for member in members:
                if member.flag_bits & 0x1:
                    raise DocumentExtractionRejected(f"encrypted {document_kind} is unsupported", code="extraction_unsupported_content")
                if member.file_size < 0 or member.compress_size < 0:
                    raise DocumentExtractionRejected(f"{document_kind} archive metadata is invalid", code="extraction_invalid_document")
                uncompressed += member.file_size
                if uncompressed > MAX_OFFICE_UNCOMPRESSED_BYTES:
                    raise DocumentExtractionRejected(f"{document_kind} archive is too large to extract", code="extraction_resource_limit")
                if member.file_size and not member.compress_size:
                    raise DocumentExtractionRejected(f"{document_kind} archive compression metadata is invalid", code="extraction_invalid_document")
                if member.compress_size and member.file_size / member.compress_size > MAX_OFFICE_COMPRESSION_RATIO:
                    raise DocumentExtractionRejected(f"{document_kind} archive compression ratio is unsafe", code="extraction_resource_limit")
    except DocumentExtractionRejected:
        raise
    except (BadZipFile, OSError) as error:
        raise DocumentExtractionRejected(f"{document_kind} archive is invalid", code="extraction_invalid_document") from error


def validate_docx_archive(source: str) -> None:
    """Fence Word ZIP metadata before a third-party DOCX loader can expand it."""

    path = Path(source)
    _require_regular_bounded_file(path)
    _validate_office_archive(path=path, document_kind="DOCX", required_member="word/document.xml")


class _DocxNumbering:
    """Conservative decimal/Unicode-bullet resolver; unsupported lists fail closed."""

    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    def __init__(self, numbering, styles):
        self.numbers = {} if numbering is None else {n.get(self.namespace + "numId"): n for n in numbering.findall(self.namespace + "num")}
        self.abstracts = {} if numbering is None else {n.get(self.namespace + "abstractNumId"): n for n in numbering.findall(self.namespace + "abstractNum")}
        self.styles = {} if styles is None else {n.get(self.namespace + "styleId"): n for n in styles.findall(self.namespace + "style")}
        self.default_style = next((key for key, node in self.styles.items()
            if node.get(self.namespace + "type") == "paragraph" and node.get(self.namespace + "default") in {"1", "true", "on"}), None)
        self.counts: dict[str, dict[int, int]] = {}

    def reject(self):
        raise DocumentExtractionRejected("DOCX numbering definition is unsupported", code="extraction_unsupported_content")

    def value(self, node, tag, default=None):
        child = None if node is None else node.find(self.namespace + tag)
        return default if child is None else child.get(self.namespace + "val", default)

    def prefix(self, paragraph):
        ns = self.namespace
        props = paragraph.find(ns + "pPr")
        numbering = None if props is None else props.find(ns + "numPr")
        direct_numbering = numbering is not None
        style_id = self.value(props, "pStyle", self.default_style)
        # Partial direct numbering plus style inheritance needs the complete
        # OOXML style/level association cascade. Do not silently substitute 0.
        if numbering is not None and self.value(numbering, "numId") != "0" and style_id and self.value(numbering, "ilvl") is None:
            self.reject()
        seen = set()
        while numbering is None and style_id:
            if style_id in seen:
                self.reject()
            seen.add(style_id)
            style = self.styles.get(style_id)
            if style is None:
                break
            style_props = style.find(ns + "pPr")
            numbering = None if style_props is None else style_props.find(ns + "numPr")
            style_id = self.value(style, "basedOn")
        if numbering is None:
            return ""
        number_id = self.value(numbering, "numId")
        if number_id == "0":
            return ""
        try:
            level = int(self.value(numbering, "ilvl", "0"))
            if not 0 <= level <= 8:
                self.reject()
            num = self.numbers.get(number_id)
            abstract = self.abstracts.get(self.value(num, "abstractNumId"))
            if abstract is None or self.value(abstract, "numStyleLink") is not None or self.value(abstract, "styleLink") is not None:
                self.reject()
            if any(key.endswith("}restartNumberingAfterBreak") for key in abstract.attrib):
                self.reject()
            levels = {int(n.get(ns + "ilvl")): n for n in abstract.findall(ns + "lvl")}
            if not direct_numbering:
                associated = [index for index, node in levels.items() if self.value(node, "pStyle") in seen]
                # OOXML paragraph-style numbering uses lvl/pStyle association;
                # a style's ilvl is not a reliable replacement for that binding.
                if len(associated) != 1:
                    self.reject()
                level = associated[0]
            starts = {}
            for index, definition in levels.items():
                if not 0 <= index <= 8:
                    self.reject()
                if any(definition.find(ns + tag) is not None for tag in ("lvlRestart", "isLgl", "legacy", "lvlPicBulletId")):
                    self.reject()
                starts[index] = int(self.value(definition, "start"))
                if not 0 <= starts[index] <= 1_000_000:
                    self.reject()
            for override in num.findall(ns + "lvlOverride"):
                if override.find(ns + "lvl") is not None:
                    self.reject()
                index = int(override.get(ns + "ilvl"))
                if index not in levels:
                    self.reject()
                starts[index] = int(self.value(override, "startOverride"))
                if not 0 <= starts[index] <= 1_000_000:
                    self.reject()
            definition = levels[level]
            fmt = self.value(definition, "numFmt")
            pattern = self.value(definition, "lvlText")
            if fmt == "bullet":
                run_props = definition.find(ns + "rPr")
                if run_props is not None and run_props.find(ns + "rFonts") is not None:
                    # Font-specific glyph maps are not Unicode semantics.
                    self.reject()
                if pattern not in {"•", "◦", "▪", "–", "-"}:
                    self.reject()
                return pattern + " "
            if fmt != "decimal" or not pattern:
                self.reject()
            import re
            references = [int(x) - 1 for x in re.findall(r"%([1-9])", pattern)]
            if not references or any(x > level or x not in levels or self.value(levels[x], "numFmt") != "decimal" for x in references):
                self.reject()
            if "%" in re.sub(r"%[1-9]", "", pattern):
                self.reject()
            counts = self.counts.setdefault(number_id, {})
            if any(reference < level and reference not in counts for reference in references):
                # No invented parent number when a nested list begins first.
                self.reject()
            counts[level] = counts.get(level, starts[level] - 1) + 1
            for index in list(counts):
                if index > level:
                    del counts[index]
            rendered = re.sub(r"%([1-9])", lambda m: str(counts.get(int(m[1]) - 1, starts[int(m[1]) - 1])), pattern)
            return rendered + " "
        except (TypeError, ValueError, KeyError):
            self.reject()


def load_docx_documents(source: str) -> list[Document]:
    """Retain paragraph/table order without inventing physical Word pages.

    Simple table rows use tabs for columns, including blank columns. Merged
    or nested tables need a richer representation and are rejected explicitly.
    """
    from lxml import etree

    validate_docx_archive(source)
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    parts: list[str] = []
    characters = 0

    def append(text: str) -> None:
        nonlocal characters
        characters += len(text) + 1
        if characters > MAX_EXTRACTED_CHARACTERS:
            raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
        parts.append(text)

    def paragraph(element) -> str:
        fragments = []
        for child in element.iter():
            if child.tag == namespace + "t":
                fragments.append(child.text or "")
            elif child.tag == namespace + "tab":
                fragments.append("\t")
            elif child.tag in {namespace + "br", namespace + "cr"}:
                fragments.append("\n")
            elif child.tag == namespace + "noBreakHyphen":
                fragments.append("\u2011")
            elif child.tag == namespace + "softHyphen":
                fragments.append("\u00ad")
        return numbering.prefix(element) + "".join(fragments)

    try:
        with ZipFile(source) as archive:
            names = archive.namelist()
            def parse_part(name):
                parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
                element = etree.fromstring(archive.read(name), parser=parser)
                if element.getroottree().docinfo.doctype:
                    raise DocumentExtractionRejected("DOCX XML declarations are unsupported", code="extraction_unsupported_content")
                return element
            numbering = _DocxNumbering(
                parse_part("word/numbering.xml") if "word/numbering.xml" in names else None,
                parse_part("word/styles.xml") if "word/styles.xml" in names else None,
            )
            # Resolve only section-referenced internal parts. ZIP filenames
            # alone are not evidence a header/footer belongs to this document.
            document_root = parse_part("word/document.xml")
            document_body = document_root.find(namespace + "body")
            if document_body is None:
                raise DocumentExtractionRejected("DOCX body is missing", code="extraction_invalid_document")
            relationship_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
            reference_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
            relationships = {}
            if "word/_rels/document.xml.rels" in names:
                for relation in parse_part("word/_rels/document.xml.rels"):
                    if relation.tag == relationship_ns + "Relationship":
                        key = relation.get("Id")
                        if key in relationships:
                            raise DocumentExtractionRejected("DOCX relationships are ambiguous", code="extraction_invalid_document")
                        relationships[key] = relation
            stories = []
            section_blocks = []
            inherited = {}
            included_parts = set()
            def section(properties):
                nonlocal section_blocks
                for kind in ("header", "footer"):
                    references = [] if properties is None else properties.findall(namespace + kind + "Reference")
                    if len(references) > 1 or any(ref.get(namespace + "type", "default") != "default" for ref in references):
                        raise DocumentExtractionRejected("DOCX conditional header/footer layout is unsupported", code="extraction_unsupported_content")
                    if references:
                        relation = relationships.get(references[0].get(reference_ns + "id"))
                        expected = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/" + kind
                        if relation is None or relation.get("Type") != expected or relation.get("TargetMode", "Internal") != "Internal":
                            raise DocumentExtractionRejected("DOCX header/footer relationship is unsupported", code="extraction_unsupported_content")
                        import posixpath
                        target = relation.get("Target", "")
                        resolved = posixpath.normpath(posixpath.join("word", target))
                        if not target or "\\" in target or resolved not in names or not resolved.startswith("word/") or not resolved.endswith(".xml"):
                            raise DocumentExtractionRejected("DOCX header/footer target is invalid", code="extraction_invalid_document")
                        inherited[kind] = resolved
                header, footer = inherited.get("header"), inherited.get("footer")
                if header and header not in included_parts:
                    stories.append((header, parse_part(header), None))
                    included_parts.add(header)
                stories.append(("word/document.xml", document_root, tuple(section_blocks)))
                if footer and footer not in included_parts:
                    stories.append((footer, parse_part(footer), None))
                    included_parts.add(footer)
                section_blocks = []
            for block in document_body:
                if block.tag == namespace + "sectPr":
                    section(block)
                else:
                    section_blocks.append(block)
                    props = block.find(namespace + "pPr") if block.tag == namespace + "p" else None
                    boundary = None if props is None else props.find(namespace + "sectPr")
                    if boundary is not None:
                        section(boundary)
            if section_blocks:
                section(None)
            body_counts = {}
            validated_stories = set()
            for name, root, selected_blocks in stories:
                # Body numbering continues across sections. Distinct header/
                # footer stories never advance the body's list counters.
                numbering.counts = body_counts if name == "word/document.xml" else {}
                unsupported = {
                    "drawing", "pict", "object", "txbxContent", "altChunk",
                    "footnoteReference", "endnoteReference", "del", "ins", "sdt",
                    "sym", "moveFrom", "moveTo", "vanish", "customXml",
                    "fldSimple", "fldChar", "instrText",
                }
                unsupported_tags = {namespace + tag for tag in unsupported}
                math_namespace = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
                unsupported_tags.update({math_namespace + "oMath", math_namespace + "oMathPara"})
                unsupported_tags.add("{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent")
                if name not in validated_stories and any(node.tag in unsupported_tags for node in root.iter()):
                    raise DocumentExtractionRejected("DOCX contains unsupported embedded or revision content", code="extraction_unsupported_content")
                validated_stories.add(name)
                body = root.find(namespace + "body") if name == "word/document.xml" else root
                if body is None:
                    raise DocumentExtractionRejected("DOCX body is missing", code="extraction_invalid_document")
                for block in (selected_blocks if selected_blocks is not None else body):
                    if block.tag == namespace + "p":
                        append(paragraph(block))
                    elif block.tag == namespace + "tbl":
                        if any(node.tag in {namespace + "gridSpan", namespace + "vMerge", namespace + "hMerge", namespace + "gridBefore", namespace + "gridAfter"} for node in block.iter()) or len(list(block.iter(namespace + "tbl"))) != 1:
                            raise DocumentExtractionRejected("DOCX merged or nested tables are unsupported", code="extraction_unsupported_content")
                        for row in block.findall(namespace + "tr"):
                            cells = ["\n".join(paragraph(p) for p in cell.findall(namespace + "p")) for cell in row.findall(namespace + "tc")]
                            append("\t".join(cells))
                    elif block.tag != namespace + "sectPr":
                        raise DocumentExtractionRejected("DOCX block structure is unsupported", code="extraction_unsupported_content")
    except DocumentExtractionRejected:
        raise
    except (etree.XMLSyntaxError, BadZipFile, KeyError, OSError) as error:
        raise DocumentExtractionRejected("DOCX could not be parsed safely", code="extraction_invalid_document") from error
    text = "\n".join(parts).strip("\r\n")
    if not text.strip():
        raise DocumentExtractionRejected("DOCX did not contain indexable text", code="extraction_invalid_document")
    return [Document(page_content=text, metadata={"source": source, "extraction_policy": "docx-ordered-tables-v2"})]


def _shape_text(
    shape, parts: list[str], *, nodes: list[int], depth: int = 0, tolerant: bool = False,
    pictures: list[bytes] | None = None, omitted: list[int] | None = None,
) -> None:
    """Collect a slide's text shapes in drawing order, and its pictures.

    A picture's bytes go to ``pictures`` for OCR (2026-11-16, owner: lectures
    are mostly pictures).  Any other shape with no text (a chart, a media or
    OLE frame) is counted in ``omitted[0]``; a line or connector carries no
    content and is passed over.  ``tolerant`` is kept for the LMS caller and
    no longer changes the result.
    """

    del tolerant
    if depth > MAX_PPTX_GROUP_DEPTH:
        raise DocumentExtractionRejected("PPTX shape nesting is unsafe", code="extraction_resource_limit")
    nodes[0] += 1
    if nodes[0] > MAX_PPTX_SHAPE_NODES:
        raise DocumentExtractionRejected("PPTX contains too many shapes", code="extraction_resource_limit")

    if getattr(shape, "has_table", False):
        for row in shape.table.rows:
            # Keep cell positions (including blanks) and row boundaries. A
            # flat list can attach a dose or negation to the wrong heading.
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                parts.append("\t".join(cells))
    if getattr(shape, "has_text_frame", False):
        text = shape.text.strip()
        if text:
            parts.append(text)
    nested = getattr(shape, "shapes", None)
    if nested is not None:
        for child in nested:
            _shape_text(child, parts, nodes=nodes, depth=depth + 1, pictures=pictures, omitted=omitted)
        return
    if getattr(shape, "has_table", False) or getattr(shape, "has_text_frame", False):
        return
    image = None
    try:
        image = shape.image
    except (AttributeError, KeyError, ValueError):
        image = None
    if image is not None:
        if pictures is not None:
            pictures.append(image.blob)
        return
    if getattr(shape, "has_chart", False) or getattr(shape, "shape_type", None) in _PPTX_COUNTED_VISUALS:
        if omitted is not None:
            omitted[0] += 1


# --- Tracing coverage (2026-11-01): what one extraction observed ------------
#
# The ingestion trace wants the source's byte size, its page count and, when
# OCR ran, how many pages it read and for how long.  The loaders return only
# documents, and their callers (the LangGraph ingestion graph) must not change,
# so a caller that wants these facts opens ``observe_extraction()`` and the
# loaders write into it.  With no observation open (every other caller) the
# notes are no-ops: extraction behaviour, results and errors are unchanged.


@dataclass(slots=True)
class ExtractionObservation:
    """Facts one extraction noted for its trace.  Never read by extraction."""

    source_byte_size: int | None = None
    page_count: int | None = None
    ocr_page_count: int | None = None
    ocr_started_at: datetime | None = None
    ocr_ended_at: datetime | None = None


_OBSERVATION: ContextVar[ExtractionObservation | None] = ContextVar("rag_extraction_observation", default=None)


@contextmanager
def observe_extraction() -> Iterator[ExtractionObservation]:
    """Collect the facts the loaders note inside this block (same context)."""

    observation = ExtractionObservation()
    token = _OBSERVATION.set(observation)
    try:
        yield observation
    finally:
        _OBSERVATION.reset(token)


def note_extraction(**facts: object) -> None:
    """Record facts on the open observation, if any.  Never raises."""

    try:
        observation = _OBSERVATION.get()
        if observation is None:
            return
        for name, value in facts.items():
            if hasattr(observation, name):
                setattr(observation, name, value)
    except Exception:
        return


@dataclass(slots=True)
class _Slide:
    """One slide, whichever presentation format it came from."""

    index: int
    texts: list[str]
    pictures: list[bytes]
    visuals_omitted: int
    notes: list[str]


def _pptx_slides(path: Path) -> list[_Slide]:
    _validate_office_archive(path=path, document_kind="PPTX", required_member="ppt/presentation.xml")
    try:
        from pptx import Presentation
    except ImportError as error:  # pragma: no cover - exercised via import boundary in minimal images
        raise DocumentExtractionUnavailable("PPTX support requires python-pptx") from error
    try:
        presentation = Presentation(str(path))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise DocumentExtractionRejected("PPTX could not be parsed safely", code="extraction_invalid_document") from error
    if len(presentation.slides) > MAX_PDF_PAGES:
        raise DocumentExtractionRejected("PPTX exceeds MAX_PDF_PAGES", code="extraction_resource_limit")
    slides: list[_Slide] = []
    for slide_index, slide in enumerate(presentation.slides):
        parts: list[str] = []
        pictures: list[bytes] = []
        omitted = [0]
        nodes = [0]
        for shape in slide.shapes:
            _shape_text(shape, parts, nodes=nodes, pictures=pictures, omitted=omitted)
        notes: list[str] = []
        if slide.has_notes_slide:
            text = slide.notes_slide.notes_text_frame.text.strip() if slide.notes_slide.notes_text_frame else ""
            if text:
                notes.append(text)
        slides.append(_Slide(slide_index, parts, pictures, omitted[0], notes))
    return slides


def _ppt_slides(path: Path) -> list[_Slide]:
    try:
        legacy = read_legacy_ppt(path)
    except LegacyPptRejected as error:
        raise DocumentExtractionRejected(f"PPT could not be read safely: {error}", code=error.code) from error
    except ImportError as error:  # pragma: no cover - exercised via import boundary in minimal images
        raise DocumentExtractionUnavailable("PPT support requires olefile") from error
    if len(legacy) > MAX_PDF_PAGES:
        raise DocumentExtractionRejected("PPT exceeds MAX_PDF_PAGES", code="extraction_resource_limit")
    return [
        _Slide(slide.index, list(slide.texts), [picture.data for picture in slide.pictures], slide.visuals_omitted, list(slide.notes))
        for slide in legacy
    ]


def require_tesseract() -> tuple[str, tuple[str, ...]]:
    """The local tesseract command and the configured language data it has."""

    tesseract = shutil.which(os.getenv("RAG_OCR_TESSERACT", "tesseract"))
    if tesseract is None:
        raise DocumentExtractionUnavailable("Slide picture OCR requires a local tesseract")
    languages = _configured_languages()
    try:
        result = subprocess.run(
            [tesseract, "--list-langs"], check=True, capture_output=True, text=True, timeout=OCR_COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DocumentExtractionUnavailable("Tesseract OCR capability check failed") from error
    available = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    if set(languages) - available:
        raise DocumentExtractionUnavailable("Configured Tesseract OCR language data is unavailable")
    return tesseract, languages


def _confident_ocr(
    tesseract: str, image_path: Path, languages: tuple[str, ...], *, min_words: int, started_at: float, failure: str,
) -> str:
    """Confident words of one prepared PNG: Otsu first, then the configured retry method."""

    settings = SlideImageOcrSettings.from_environment()
    methods = [0] + ([settings.retry_thresholding_method] if settings.retry_thresholding_method not in (-1, 0) else [])
    for method in methods:
        tsv = _run_checked(
            [tesseract, str(image_path), "stdout", "-l", "+".join(languages), "--psm", "3",
             "-c", f"thresholding_method={method}", "tsv"],
            timeout=_ocr_command_timeout(started_at=started_at),
            failure=failure,
        ).stdout
        text = confident_text(tsv, min_word_confidence=settings.min_word_confidence, min_words=min_words)
        if text:
            return text
    return ""


def _ocr_slide_pictures(slides: list[_Slide]) -> dict[int, list[str]]:
    """slide index -> the confident text of its pictures (``slide_image_ocr``)."""

    settings = SlideImageOcrSettings.from_environment()
    if not settings.enabled or not any(slide.pictures for slide in slides):
        return {}
    tesseract, configured = require_tesseract()
    languages = ocr_languages(configured, "\n".join(text for slide in slides for text in slide.texts + slide.notes))
    found: dict[int, list[str]] = {}
    read = 0
    started_at = monotonic()
    note_extraction(ocr_started_at=datetime.now(UTC))
    with tempfile.TemporaryDirectory(prefix="rag-slide-ocr-") as directory:
        image_path = Path(directory) / "picture.png"
        for slide in slides:
            for picture in slide.pictures:
                if read >= settings.max_images_per_document:
                    break
                png = png_for_ocr(
                    picture, min_pixels=settings.min_pixels, max_pixels=MAX_OCR_PAGE_PIXELS,
                    upscale_min_side=settings.upscale_min_side,
                )
                if png is None:
                    continue
                read += 1
                image_path.write_bytes(png)
                text = _confident_ocr(
                    tesseract, image_path, languages, min_words=settings.min_words,
                    started_at=started_at, failure="Slide picture OCR failed",
                )
                if text:
                    found.setdefault(slide.index, []).append(text)
    note_extraction(ocr_page_count=read, ocr_ended_at=datetime.now(UTC))
    return found


def _slide_document_text(slide: _Slide, picture_texts: list[str]) -> str:
    parts = [text for text in slide.texts if text]
    if picture_texts:
        parts.append("[Image text]\n" + "\n".join(picture_texts))
    if slide.notes:
        parts.append("[Speaker notes]\n" + "\n".join(slide.notes))
    return "\n".join(parts).strip("\r\n ")


def _presentation_documents(path: Path, slides: list[_Slide], kind: str) -> tuple[list[Document], dict[int, str]]:
    """One Document per slide with text, and the slides without (index -> ``no_text``)."""

    note_extraction(page_count=len(slides))
    picture_texts = _ocr_slide_pictures(slides)
    documents: list[Document] = []
    empty: dict[int, str] = {}
    characters = 0
    for slide in slides:
        text = _slide_document_text(slide, picture_texts.get(slide.index, []))
        if not text:
            empty[slide.index] = "no_text"
            continue
        characters += len(text)
        if characters > MAX_EXTRACTED_CHARACTERS:
            raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
        documents.append(Document(
            page_content=text,
            metadata={
                "source": str(path), "page": slide.index, "slide": slide.index,
                "extraction_policy": PRESENTATION_EXTRACTION_POLICY, "format": kind,
                "images": len(slide.pictures), "images_with_text": len(picture_texts.get(slide.index, [])),
                "visuals_omitted": slide.visuals_omitted,
            },
        ))
    return documents, empty


def _load_presentation(source: str, kind: str) -> list[Document]:
    path = Path(source)
    _require_regular_bounded_file(path)
    slides = _pptx_slides(path) if kind == "pptx" else _ppt_slides(path)
    documents, _empty = _presentation_documents(path, slides, kind)
    # A blank slide or a picture with no readable text omits nothing a
    # student can read; its pictures are counted in the metadata.
    if not documents:
        raise DocumentExtractionRejected(f"{kind.upper()} did not contain indexable text", code="extraction_invalid_document")
    return documents


def load_pptx_documents(source: str) -> list[Document]:
    """Slide text, speaker notes and OCR of slide pictures from a bounded PPTX container."""

    return _load_presentation(source, "pptx")


def load_ppt_documents(source: str) -> list[Document]:
    """The same as ``load_pptx_documents`` for a legacy binary ``.ppt`` (``legacy_ppt``)."""

    return _load_presentation(source, "ppt")


@dataclass(frozen=True, slots=True)
class OcrCapabilities:
    renderer: str
    tesseract: str
    languages: tuple[str, ...]


def _configured_languages() -> tuple[str, ...]:
    raw = os.getenv("RAG_OCR_LANGUAGES", "eng+ara")
    languages = tuple(part.strip() for part in raw.split("+") if part.strip())
    if not languages or any(not language.isascii() or not language.replace("_", "").isalnum() for language in languages):
        raise DocumentExtractionUnavailable("OCR language configuration is invalid")
    return languages


def require_ocr_capabilities() -> OcrCapabilities:
    """Validate commands and language data before any scan rendering begins."""

    renderer = shutil.which(os.getenv("RAG_OCR_RENDERER", "pdftoppm"))
    tesseract = shutil.which(os.getenv("RAG_OCR_TESSERACT", "tesseract"))
    if renderer is None or tesseract is None:
        raise DocumentExtractionUnavailable(
            "Scanned PDF OCR requires local pdftoppm and tesseract capabilities"
        )
    languages = _configured_languages()
    try:
        result = subprocess.run(
            [tesseract, "--list-langs"],
            check=True,
            capture_output=True,
            text=True,
            timeout=OCR_COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DocumentExtractionUnavailable("Tesseract OCR capability check failed") from error
    available = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    missing = set(languages) - available
    if missing:
        raise DocumentExtractionUnavailable("Configured Tesseract OCR language data is unavailable")
    return OcrCapabilities(renderer=renderer, tesseract=tesseract, languages=languages)


def _page_pixels(page, *, dpi: int = 200) -> int:
    box = page.mediabox
    width = max(0.0, float(box.width))
    height = max(0.0, float(box.height))
    pixels = int((width * dpi / 72) * (height * dpi / 72))
    if pixels <= 0 or pixels > MAX_OCR_PAGE_PIXELS:
        raise DocumentExtractionRejected("PDF OCR page exceeds pixel safety limit", code="extraction_resource_limit")
    return pixels


def _run_checked(command: list[str], *, timeout: int, failure: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DocumentExtractionUnavailable("PDF OCR capability became unavailable") from error
    except subprocess.CalledProcessError as error:
        raise DocumentExtractionRejected(failure) from error


def _ocr_command_timeout(*, started_at: float) -> int:
    remaining = OCR_DOCUMENT_TIMEOUT_SECONDS - (monotonic() - started_at)
    if remaining <= 0:
        raise DocumentExtractionRejected("PDF OCR exceeded document timeout", code="extraction_timeout")
    return max(1, min(OCR_COMMAND_TIMEOUT_SECONDS, int(remaining)))


from .pdf_quality_policy import (
    PDF_ARABIC_QUALITY_POLICY, PDF_QUALITY_TIMEOUT_SECONDS, PDF_QUALITY_MAX_OUTPUT_BYTES,
    ARABIC_LETTER_PATTERN, NUMERIC_LEXEME_PATTERN, NEGATION_LEXEME_PATTERN,
)
_ARABIC_LETTER = re.compile(ARABIC_LETTER_PATTERN)
_NUMERIC_LEXEME = re.compile(NUMERIC_LEXEME_PATTERN)
_NEGATION_LEXEME = re.compile(NEGATION_LEXEME_PATTERN)


def _quality_uncertain():
    return DocumentExtractionRejected("PDF text extraction requires review", code="extraction_quality_uncertain")


def _bounded_pdf_comparison(command: list[str], *, deadline: float, max_bytes: int) -> bytes:
    """Drain a fixed local command with hard output/deadline caps; never log text."""
    if max_bytes < 1 or monotonic() >= deadline:
        raise _quality_uncertain()
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        assert process.stdout is not None
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise _quality_uncertain()
                if not selector.select(timeout=remaining):
                    raise _quality_uncertain()
                block = os.read(process.stdout.fileno(), min(65536, max_bytes - len(output) + 1))
                if not block:
                    break
                output.extend(block)
                if len(output) > max_bytes:
                    raise _quality_uncertain()
        if process.wait(timeout=max(0.001, deadline - monotonic())) != 0:
            raise _quality_uncertain()
        return bytes(output)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _quality_uncertain() from error
    finally:
        if process is not None:
            # Also terminate descendants retaining stdout after their parent
            # exits; a deadline must release the actual local parser work.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


def _check_arabic_pdf_quality(path: Path, texts: list[str], *, deadline: float) -> None:
    """A disagreement gate, never an assertion that agreeing engines are correct.

    Compare exact ordered lexemes: no Arabic spelling/digit normalization or
    correction. Raw alternatives stay in memory only; originals use the normal
    staged source retention. Applies to newly extracted text PDFs, not indexes.
    """
    if _arabic_pdf_quality_failures(path, texts, deadline=deadline, stop_at_first=True):
        raise _quality_uncertain()


def _arabic_pdf_quality_failures(path: Path, texts: list[str], *, deadline: float, stop_at_first: bool) -> list[int]:
    """Indexes of the sensitive pages the cross-parser gate cannot confirm.

    The strict gate stops at the first one and refuses the file; the LMS
    tolerant extraction (decision ق-K) collects every one and leaves those
    pages out.  Any comparison that cannot run (no ``pdftotext``, a deadline,
    an output cap, undecodable output) counts as a failure for its page.
    """
    sensitive = [(index, text) for index, text in enumerate(texts)
                 if _ARABIC_LETTER.search(text) and (_NUMERIC_LEXEME.search(text) or _NEGATION_LEXEME.search(text))]
    if not sensitive:
        return []
    executable = shutil.which("pdftotext")
    if executable is None:
        return [sensitive[0][0]] if stop_at_first else [index for index, _ in sensitive]
    failures: list[int] = []
    remaining_bytes = PDF_QUALITY_MAX_OUTPUT_BYTES
    for index, text in sensitive:
        try:
            raw = _bounded_pdf_comparison([executable, "-enc", "UTF-8", "-f", str(index + 1), "-l", str(index + 1), str(path.resolve()), "-"],
                                          deadline=deadline, max_bytes=remaining_bytes)
            remaining_bytes -= len(raw)
            compared = raw.decode("utf-8", errors="strict")
            agrees = (_NUMERIC_LEXEME.findall(text) == _NUMERIC_LEXEME.findall(compared)
                      and _NEGATION_LEXEME.findall(text) == _NEGATION_LEXEME.findall(compared))
        except UnicodeDecodeError:
            agrees = False
        except DocumentExtractionRejected as error:
            if error.code != "extraction_quality_uncertain":
                raise
            agrees = False
        if not agrees:
            failures.append(index)
            if stop_at_first:
                break
    return failures


#: How much of the page one fill must cover for a textless page to count as a
#: decorative full-page colour fill.  Slightly below 1 so a fill that stops a
#: hair short of the edge (or a producer's rounding) is still a fill, while a
#: band, a box or any smaller shape is not.
try:
    PDF_DECORATIVE_FILL_MIN_COVERAGE = float(os.getenv("RAG_PDF_DECORATIVE_FILL_MIN_COVERAGE", "0.95"))
except ValueError as error:  # pragma: no cover - import-time settings validation
    raise RuntimeError("RAG_PDF_DECORATIVE_FILL_MIN_COVERAGE must be a number") from error
if not 0.5 <= PDF_DECORATIVE_FILL_MIN_COVERAGE <= 1.0:
    raise RuntimeError("RAG_PDF_DECORATIVE_FILL_MIN_COVERAGE must be 0.5..1.0")

# Content-stream operators a decorative fill may use: colour-space and colour
# setup (every colour operator family), a neutral graphics state, save /
# restore, and a rectangle path that is filled.  Anything else -- text (BT/Tj),
# an XObject (Do), an inline image (BI/ID/EI), a shading (sh), a transform
# (cm), a clip (W) or a stroke -- keeps the page OCR-bound.
_PDF_DECORATIVE_COLOUR_OPERATORS = frozenset({b"rg", b"RG", b"g", b"G", b"k", b"K", b"sc", b"SC", b"scn", b"SCN"})
_PDF_DECORATIVE_COLOUR_SPACE_OPERATORS = frozenset({b"cs", b"CS"})
_PDF_DECORATIVE_FILL_OPERATORS = frozenset({b"f", b"F", b"f*"})
_PDF_DEVICE_COLOUR_SPACES = frozenset({"/DeviceRGB", "/DeviceGray", "/DeviceCMYK"})
# PieceInfo/LastModified/Tabs are non-rendering producer metadata.
_PDF_DECORATIVE_PAGE_KEYS = frozenset({
    "/Type", "/Parent", "/Resources", "/MediaBox", "/Contents",
    "/CropBox", "/ArtBox", "/BleedBox", "/TrimBox", "/Rotate", "/Tabs", "/PieceInfo", "/LastModified",
})
_PDF_DECORATIVE_RESOURCE_KEYS = frozenset({"/ExtGState", "/ColorSpace", "/ProcSet"})


def _decorative_pdf_full_page_fill(page: object, reader: object) -> bool:
    """Recognize one deliberately narrow kind of textless decorative page.

    A textless page normally needs OCR.  The exception is a page whose entire
    content stream only sets up colour (any colour operator, in a device or a
    named non-pattern colour space), applies neutral graphics states, and
    fills untransformed rectangles each covering at least
    ``PDF_DECORATIVE_FILL_MIN_COVERAGE`` of its MediaBox -- a solid colour
    verso or section divider.  Text, images (XObjects or inline), forms,
    patterns, shadings, transforms, clips, annotations and every parsing
    ambiguity return ``False``, so a scan still goes to OCR and still fails
    closed when OCR finds nothing.
    """

    try:
        from pypdf.generic import ContentStream

        # A crop, rotation, annotation, or any other page-level surface can
        # make an apparently simple content stream visually meaningful.
        # Standard print boxes are accepted only when identical to MediaBox.
        if set(page.keys()) - _PDF_DECORATIVE_PAGE_KEYS:
            return False
        media_box = page.mediabox
        bounds = tuple(_finite_pdf_number(value) for value in (media_box.left, media_box.bottom, media_box.right, media_box.top))
        if any(value is None for value in bounds):
            return False
        if any(
            not _same_pdf_box(page.get(key), bounds)
            for key in ("/CropBox", "/ArtBox", "/BleedBox", "/TrimBox")
            if page.get(key) is not None
        ) or _finite_pdf_number(page.get("/Rotate", 0)) != 0:
            return False
        resources = _pdf_object(page.get("/Resources"))
        if not isinstance(resources, Mapping) or set(resources) - _PDF_DECORATIVE_RESOURCE_KEYS:
            return False
        ext_states = _pdf_object(resources.get("/ExtGState", {}))
        colour_spaces = _pdf_object(resources.get("/ColorSpace", {}))
        if not isinstance(ext_states, Mapping) or not isinstance(colour_spaces, Mapping):
            return False
        stream = page.get_contents()
        if stream is None:
            return False
        operations = ContentStream(stream, reader).operations
        if not operations or len(operations) > 64:
            return False
        left, bottom, right, top = bounds
        if not (right > left and top > bottom):
            return False
        filled = False
        pending_rectangle = False
        depth = 0
        for operands, operator in operations:
            if operator in _PDF_DECORATIVE_COLOUR_OPERATORS:
                # Numeric components only: a name operand selects a pattern.
                if not operands or any(_finite_pdf_number(value) is None for value in operands):
                    return False
            elif operator in _PDF_DECORATIVE_COLOUR_SPACE_OPERATORS:
                if len(operands) != 1 or not _plain_pdf_colour_space(str(operands[0]), colour_spaces):
                    return False
            elif operator == b"gs":
                if len(operands) != 1 or str(operands[0]) not in ext_states:
                    return False
                if not _neutral_pdf_graphics_state(ext_states[str(operands[0])]):
                    return False
            elif operator == b"q" and not operands:
                depth += 1
            elif operator == b"Q" and not operands:
                depth -= 1
                if depth < 0:
                    return False
            elif operator == b"re":
                if pending_rectangle or len(operands) != 4:
                    return False
                values = tuple(_finite_pdf_number(value) for value in operands)
                if any(value is None for value in values):
                    return False
                if _rectangle_page_coverage(values, bounds) < PDF_DECORATIVE_FILL_MIN_COVERAGE:
                    return False
                pending_rectangle = True
            elif operator in _PDF_DECORATIVE_FILL_OPERATORS:
                if operands or not pending_rectangle:
                    return False
                pending_rectangle = False
                filled = True
            else:
                return False
        return filled and not pending_rectangle and depth == 0
    except Exception:
        return False


def _pdf_object(value: object) -> object:
    return value.get_object() if hasattr(value, "get_object") else value


def _plain_pdf_colour_space(name: str, colour_spaces: Mapping) -> bool:
    """A device colour space, or a named one that is not a pattern space.

    A pattern colour space can paint arbitrary content (a tiling pattern is
    a content stream of its own), so it never counts as a plain colour.
    """

    if name in _PDF_DEVICE_COLOUR_SPACES:
        return True
    if name not in colour_spaces:
        return False
    space = _pdf_object(colour_spaces[name])
    family = space[0] if isinstance(space, (list, tuple)) and space else space
    family = str(_pdf_object(family))
    return family in {"/ICCBased", "/CalRGB", "/CalGray", "/Lab", "/Separation", "/DeviceN", "/Indexed"} | _PDF_DEVICE_COLOUR_SPACES


def _rectangle_page_coverage(rectangle: tuple[float | None, ...], bounds: tuple[float | None, ...]) -> float:
    """The share of the page box a ``re`` rectangle paints (0..1)."""

    x, y, width, height = rectangle
    left, bottom, right, top = bounds
    x0, x1 = sorted((x, x + width))
    y0, y1 = sorted((y, y + height))
    overlap = max(0.0, min(x1, right) - max(x0, left)) * max(0.0, min(y1, top) - max(y0, bottom))
    return overlap / ((right - left) * (top - bottom))


def _finite_pdf_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if isfinite(numeric) else None


def _same_pdf_number(left: float, right: float) -> bool:
    # PDF coordinate precision is decimal, so this is an exact-geometry
    # comparison with only a small parser-representation tolerance.
    return abs(left - right) <= 1e-6


def _same_pdf_box(value: object, bounds: tuple[float | None, ...]) -> bool:
    try:
        values = tuple(_finite_pdf_number(item) for item in value)
    except TypeError:
        return False
    return len(values) == 4 and all(
        item is not None and expected is not None and _same_pdf_number(item, expected)
        for item, expected in zip(values, bounds, strict=True)
    )


def _neutral_pdf_graphics_state(value: object) -> bool:
    value = value.get_object() if hasattr(value, "get_object") else value
    if not isinstance(value, Mapping):
        return False
    allowed = {"/Type", "/AIS", "/BM", "/CA", "/OP", "/OPM", "/SA", "/SMask", "/ca", "/op"}
    if set(value) - allowed:
        return False
    return (
        str(value.get("/Type", "/ExtGState")) == "/ExtGState"
        and _pdf_boolean(value.get("/AIS", False), expected=False)
        and str(value.get("/BM", "/Normal")) == "/Normal"
        and _finite_pdf_number(value.get("/CA", 1)) == 1
        and _pdf_boolean(value.get("/OP", False), expected=False)
        and value.get("/OPM", 1) == 1
        and _pdf_boolean(value.get("/SA", True), expected=True)
        and str(value.get("/SMask", "/None")) == "/None"
        and _finite_pdf_number(value.get("/ca", 1)) == 1
        and _pdf_boolean(value.get("/op", False), expected=False)
    )


def _pdf_boolean(value: object, *, expected: bool) -> bool:
    """Accept pypdf's BooleanObject without truthiness coercion."""

    try:
        from pypdf.generic import BooleanObject
    except ImportError:  # pragma: no cover - called only after PdfReader import
        return False
    if type(value) is bool:
        return value is expected
    return isinstance(value, BooleanObject) and value.value is expected


# --- BEGIN logical-order PDF text (RTL digit-reversal fix) -------------------
#
# pypdf's plain extractor (6.19.0, ``_text_extraction.get_display_str``) never
# uses glyph positions. It guesses RTL order from content-stream order by
# *prepending* every RTL or "neutral" character, and its neutral table
# (``pypdf/_utils.py`` NEUTRAL_CHARACTER_RANGES) includes Arabic-Indic and
# Persian digits plus the Arabic decimal/thousands separators. Digits are always
# laid out left-to-right, so prepending them reverses every Arabic-Indic number
# whatever order the producer stored the glyphs in (`١٥` -> `٥١`, `٠٫٥` ->
# `٥٫٠`). The same guess reverses the letters of producers that store glyphs
# in logical order (Quartz/CoreText) and, on a direction switch, discards text
# accumulated so far (FPDF/HarfBuzz lines lose whole Western-digit segments).
#
# The repair below reads where each glyph is painted, not the order it was
# written: it rebuilds each line in visual (left-to-right) order from the
# glyph geometry, then undoes the Unicode Bidirectional Algorithm display
# reordering (UAX #9 W1-W7, N1-N2, I1-I2, inverse of L2). Glyph text is the
# font's own ToUnicode output, copied verbatim: no digit-form, letter or
# presentation-form normalisation is applied. It runs only on pages whose
# pypdf text contains an RTL character, so LTR-only pages are byte-identical.

_PDF_RTL_BIDI = frozenset({"R", "AL"})
_PDF_STRONG_BIDI = frozenset({"L", "R", "AL"})
_PDF_NEUTRAL_BIDI = frozenset({"B", "S", "WS", "ON", "BN", "LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"})
_PDF_NUMBER_TOKEN = re.compile(r"[0-9\u0660-\u0669\u06f0-\u06f9]+(?:[.,:/\u066b\u066c][0-9\u0660-\u0669\u06f0-\u06f9]+)*")
_PDF_MAX_FORM_DEPTH = 8
# Inter-glyph gap, as a fraction of the font size, read as a word break when
# the producer painted no space glyph (about 2/3 of a typical space advance).
_PDF_WORD_GAP_EM = 0.2
_PDF_LINE_TOLERANCE_EM = 0.45
_PDF_MATRIX_TOLERANCE = 1e-6


class _PdfLogicalOrderUnavailable(Exception):
    """The page uses text geometry this reconstruction does not model."""


@dataclass(slots=True)
class _PdfGlyph:
    text: str
    left: float
    right: float
    baseline: float
    size: float
    order: int


def _pdf_matrix_multiply(m: list[float], n: list[float]) -> list[float]:
    return [
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5],
    ]


def _pdf_numbers(operands: list, count: int) -> list[float]:
    values = [_finite_pdf_number(value) for value in operands[:count]]
    if len(values) != count or any(value is None for value in values):
        raise _PdfLogicalOrderUnavailable("malformed text operator")
    return values  # type: ignore[return-value]


def _pdf_page_fonts(resources: object) -> dict[str, object]:
    from pypdf._font import Font

    resources = resources.get_object() if hasattr(resources, "get_object") else resources
    fonts: dict[str, object] = {}
    if not isinstance(resources, Mapping):
        return fonts
    font_resources = resources.get("/Font")
    font_resources = font_resources.get_object() if hasattr(font_resources, "get_object") else font_resources
    if not isinstance(font_resources, Mapping):
        return fonts
    for name, reference in font_resources.items():
        try:
            dictionary = reference.get_object()
            font = Font.from_font_resource(dictionary)
        except Exception:  # an unparsable font is simply unmodelled; Tf then refuses
            continue
        # Mirror pypdf's own space-width override so widths agree with it.
        if font.character_widths.get(font.space_char, 0) == 0:
            font.space_width = 200.0
        encoding = str(dictionary.get("/Encoding", ""))
        if str(dictionary.get("/Subtype")) == "/Type3" or encoding.endswith("-V"):
            font = None  # FontMatrix / vertical writing: geometry not modelled
        fonts[str(name)] = font
    return fonts


def _pdf_decode(font: object, data: bytes) -> str:
    encoding = font.encoding
    if isinstance(encoding, str):
        try:
            return data.decode(encoding, "surrogatepass")
        except (UnicodeDecodeError, LookupError):  # same fallback as pypdf
            return data.decode("charmap", "surrogatepass")
    return "".join(encoding[byte] if byte in encoding else chr(byte) for byte in data)


def _pdf_page_glyphs(page: object, reader: object, *, limit: int) -> list[_PdfGlyph]:
    """Interpret text-showing operators and record where every glyph lands."""

    from pypdf.generic import ContentStream

    glyphs: list[_PdfGlyph] = []

    def run(contents: object, resources: object, ctm: list[float], depth: int) -> None:
        if depth > _PDF_MAX_FORM_DEPTH:
            raise _PdfLogicalOrderUnavailable("form nesting too deep")
        fonts = _pdf_page_fonts(resources)
        resolved = resources.get_object() if hasattr(resources, "get_object") else resources
        xobjects = resolved.get("/XObject", {}) if isinstance(resolved, Mapping) else {}
        xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
        state = {"ctm": ctm, "font": None, "size": 0.0, "Tc": 0.0, "Tw": 0.0, "Th": 1.0, "TL": 0.0}
        stack: list[dict] = []
        tm = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        tlm = tm

        def show(data: object) -> None:
            nonlocal tm
            font = state["font"]
            if font is None:
                raise _PdfLogicalOrderUnavailable("text shown without a modelled font")
            raw = bytes(data.original_bytes if hasattr(data, "original_bytes") else data)
            size, th = state["size"], state["Th"]
            for character in _pdf_decode(font, raw):
                width = font.space_width if character == font.space_char else font.get_text_width(character)
                text = font.character_map.get(character, character)
                matrix = _pdf_matrix_multiply(tm, state["ctm"])
                a, b, c, d = matrix[:4]
                if a <= 0 or d <= 0 or abs(b) > _PDF_MATRIX_TOLERANCE * max(1.0, abs(a)) or abs(c) > _PDF_MATRIX_TOLERANCE * max(1.0, abs(d)):
                    raise _PdfLogicalOrderUnavailable("rotated, skewed or mirrored text")
                extent = width / 1000.0 * size * th
                start = matrix[4]
                if text:
                    glyphs.append(_PdfGlyph(text=text, left=start, right=start + extent * a,
                                            baseline=matrix[5], size=abs(size * d), order=len(glyphs)))
                    if len(glyphs) > limit:
                        raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
                advance = (width / 1000.0 * size + state["Tc"] + (state["Tw"] if character == " " and font.sub_type != "Type0" else 0.0)) * th
                tm = _pdf_matrix_multiply([1.0, 0.0, 0.0, 1.0, advance, 0.0], tm)

        def move(tx: float, ty: float) -> None:
            nonlocal tm, tlm
            tlm = _pdf_matrix_multiply([1.0, 0.0, 0.0, 1.0, tx, ty], tlm)
            tm = tlm

        for operands, operator in ContentStream(contents, reader, "bytes").operations:
            if operator == b"q":
                stack.append(dict(state))
            elif operator == b"Q":
                if stack:
                    state.update(stack.pop())
            elif operator == b"cm":
                state["ctm"] = _pdf_matrix_multiply(_pdf_numbers(operands, 6), state["ctm"])
            elif operator == b"BT":
                tm = tlm = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
            elif operator == b"Tf":
                if len(operands) < 2:
                    raise _PdfLogicalOrderUnavailable("malformed Tf")
                if str(operands[0]) not in fonts:
                    raise _PdfLogicalOrderUnavailable("unknown font resource")
                state["font"] = fonts[str(operands[0])]
                state["size"] = _pdf_numbers(operands[1:], 1)[0]
            elif operator == b"Tc":
                state["Tc"] = _pdf_numbers(operands, 1)[0]
            elif operator == b"Tw":
                state["Tw"] = _pdf_numbers(operands, 1)[0]
            elif operator == b"Tz":
                state["Th"] = _pdf_numbers(operands, 1)[0] / 100.0
            elif operator == b"TL":
                state["TL"] = _pdf_numbers(operands, 1)[0]
            elif operator == b"Td":
                move(*_pdf_numbers(operands, 2))
            elif operator == b"TD":
                tx, ty = _pdf_numbers(operands, 2)
                state["TL"] = -ty
                move(tx, ty)
            elif operator == b"Tm":
                tm = tlm = _pdf_numbers(operands, 6)
            elif operator == b"T*":
                move(0.0, -state["TL"])
            elif operator == b"Tj":
                if operands:
                    show(operands[0])
            elif operator == b"'":
                move(0.0, -state["TL"])
                if operands:
                    show(operands[0])
            elif operator == b'"':
                if len(operands) < 3:
                    raise _PdfLogicalOrderUnavailable("malformed \" operator")
                state["Tw"], state["Tc"] = _pdf_numbers(operands, 2)
                move(0.0, -state["TL"])
                show(operands[2])
            elif operator == b"TJ":
                for item in operands[0] if operands else []:
                    if isinstance(item, (bytes, str)):
                        show(item)
                    else:
                        adjustment = _finite_pdf_number(item)
                        if adjustment is None:
                            raise _PdfLogicalOrderUnavailable("malformed TJ")
                        tm = _pdf_matrix_multiply([1.0, 0.0, 0.0, 1.0, -adjustment / 1000.0 * state["size"] * state["Th"], 0.0], tm)
            elif operator == b"Do" and operands and isinstance(xobjects, Mapping) and str(operands[0]) in xobjects:
                xobject = xobjects[str(operands[0])].get_object()
                if str(xobject.get("/Subtype")) != "/Form":
                    continue
                matrix = _pdf_numbers(list(xobject.get("/Matrix", [1, 0, 0, 1, 0, 0])), 6)
                run(xobject, xobject.get("/Resources", resources), _pdf_matrix_multiply(matrix, state["ctm"]), depth + 1)

    run(page.get_contents(), page.get("/Resources"), [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], 0)
    return glyphs


def _pdf_bidi_class(text: str) -> str:
    classes = [unicodedata.bidirectional(character) or "ON" for character in text]
    for value in classes:
        if value in _PDF_STRONG_BIDI:
            return value
    return classes[0] if classes else "ON"


def _pdf_resolve_levels(classes: list[str], base: int, follows_ltr: frozenset[int] = frozenset()) -> list[int]:
    """UAX #9 W1-W7, N1-N2 and I1-I2 for one paragraph without embeddings.

    ``follows_ltr`` lists positions whose logical predecessor strong type is
    known to be L even though it does not precede them in ``classes`` (see
    ``_pdf_visual_line_to_logical``); W2 and W7 use that instead.
    """

    sos = "R" if base % 2 else "L"
    types = ["ON" if value in _PDF_NEUTRAL_BIDI else value for value in classes]
    previous = sos
    for index, value in enumerate(types):  # W1
        if value == "NSM":
            types[index] = previous if previous not in {"LRI", "RLI", "FSI", "PDI"} else "ON"
        previous = types[index]
    strong = sos
    for index, value in enumerate(types):  # W2
        if value in _PDF_STRONG_BIDI:
            strong = value
        elif value == "EN" and strong == "AL" and index not in follows_ltr:
            types[index] = "AN"
    types = ["R" if value == "AL" else value for value in types]  # W3
    for index in range(1, len(types) - 1):  # W4
        left, middle, right = types[index - 1], types[index], types[index + 1]
        if middle == "ES" and left == right == "EN":
            types[index] = "EN"
        elif middle == "CS" and left == right and left in {"EN", "AN"}:
            types[index] = left
    index = 0
    while index < len(types):  # W5
        if types[index] != "ET":
            index += 1
            continue
        end = index
        while end < len(types) and types[end] == "ET":
            end += 1
        if (index > 0 and types[index - 1] == "EN") or (end < len(types) and types[end] == "EN"):
            types[index:end] = ["EN"] * (end - index)
        index = end
    types = ["ON" if value in {"ES", "ET", "CS"} else value for value in types]  # W6
    strong = sos
    for index, value in enumerate(types):  # W7
        if value in {"L", "R"}:
            strong = value
        elif value == "EN" and (strong == "L" or index in follows_ltr):
            types[index] = "L"
    embedding = "R" if base % 2 else "L"
    index = 0
    while index < len(types):  # N1, N2
        if types[index] != "ON":
            index += 1
            continue
        end = index
        while end < len(types) and types[end] == "ON":
            end += 1
        before = sos if index == 0 else ("R" if types[index - 1] in {"EN", "AN"} else types[index - 1])
        after = sos if end == len(types) else ("R" if types[end] in {"EN", "AN"} else types[end])
        types[index:end] = [before if before == after else embedding] * (end - index)
        index = end
    levels = []
    for value in types:  # I1, I2
        if base % 2 == 0:
            levels.append(base + (1 if value == "R" else 2 if value in {"AN", "EN"} else 0))
        else:
            levels.append(base + (1 if value in {"L", "EN", "AN"} else 0))
    return levels


_PDF_UNIT_WORDS = frozenset({
    "g", "mg", "mcg", "µg", "μg", "ng", "pg", "kg", "l", "ml", "dl", "µl", "μl", "fl",
    "mol", "mmol", "µmol", "μmol", "nmol", "pmol", "meq", "mosm", "iu", "miu", "units", "unit",
    "mmhg", "cmh2o", "kpa", "°c", "°f", "bpm", "cm", "mm", "km", "m2", "m²", "h", "hr", "hrs",
    "min", "sec", "day", "days", "wk", "wks", "kcal", "cal",
})


def _pdf_unit_to_left(units: list[str], index: int) -> bool:
    """Whether a measurement unit is painted immediately left of ``index``."""

    end = index
    while end > 0 and units[end - 1].isspace():
        end -= 1
    start = end
    while start > 0 and _pdf_bidi_class(units[start - 1]) in {"L", "ON", "CS", "ET"} and not units[start - 1].isspace():
        start -= 1
    word = "".join(units[start:end]).lower()
    if "°" in word:  # "°C" paints as "C°": the degree sign is a neutral
        return word.replace("°", "") in {"c", "f"}
    return bool(word) and all(part in _PDF_UNIT_WORDS for part in word.split("/") if part)


def _pdf_visual_line_to_logical(units: list[str], *, page_prefers_rtl: bool) -> str:
    """Invert UAX #9 display reordering for one visually ordered line."""

    classes = [_pdf_bidi_class(unit) for unit in units]
    if not any(value in {"R", "AL", "AN"} for value in classes):
        return "".join(units)  # nothing right-to-left: paint order is logical
    strong = [value for value in classes if value in _PDF_STRONG_BIDI]
    leftmost_rtl = bool(strong) and strong[0] in _PDF_RTL_BIDI
    rightmost_rtl = bool(strong) and strong[-1] in _PDF_RTL_BIDI
    if strong and leftmost_rtl == rightmost_rtl:
        base = 1 if rightmost_rtl else 0
    else:  # No letters, or genuinely ambiguous edges: the page's script decides.
        base = 1 if page_prefers_rtl else 0
    # In an RTL line the reversed visual sequence is logical except inside
    # left-to-right runs, whose content is still reversed. W2/W7 look back
    # for the previous strong type, so for a number the right answer is the
    # strong type painted to its *left* when that is a Latin letter in the
    # same left-to-right run ("PDF: 8", "Paracetamol 500 mg").
    # The rendering cannot tell "IL-6" / "PDF: 8" (label, then number) from
    # "2.5 mg/kg" / "38.5°C" (number, then unit): both paint the Latin run to
    # the left of the number. A unit to the left is read as following the
    # number; any other Latin run is read as preceding it. Digits themselves
    # are left-to-right in every reading, so this only places whole runs.
    # The decision is made once per span between strong letters, so every
    # digit and separator of one number is always classified together.
    follows_ltr: set[int] = set()
    if base:
        last_strong, decision = None, None
        for index, value in enumerate(classes):
            if value in _PDF_STRONG_BIDI:
                last_strong, decision = value, None
                continue
            if decision is None and value in {"EN", "AN"}:
                decision = last_strong == "L" and not _pdf_unit_to_left(units, index)
            if decision:
                follows_ltr.add(len(classes) - 1 - index)
    pseudo_logical = classes[::-1] if base else classes
    levels = _pdf_resolve_levels(pseudo_logical, base, frozenset(follows_ltr))
    if base:
        levels = levels[::-1]
    items = list(zip(units, levels, strict=True))
    lowest_odd = base + 1 if base % 2 == 0 else base
    for level in range(lowest_odd, max(levels) + 1):  # inverse of rule L2
        index = 0
        while index < len(items):
            if items[index][1] < level:
                index += 1
                continue
            end = index
            while end < len(items) and items[end][1] >= level:
                end += 1
            items[index:end] = items[index:end][::-1]
            index = end
    logical = "".join(unit for unit, _ in items)
    # Invariant, not heuristic: every number is painted left-to-right, so the
    # page shows each number's digits in their true order. The rebuilt line
    # must contain exactly the painted numbers, each digit-for-digit.
    if Counter(_PDF_NUMBER_TOKEN.findall("".join(units))) != Counter(_PDF_NUMBER_TOKEN.findall(logical)):
        raise _PdfLogicalOrderUnavailable("numbers changed during reordering")
    return logical


def _pdf_attach_marks(glyphs: list[_PdfGlyph]) -> list[_PdfGlyph]:
    """Keep each combining mark with its base letter.

    A mark is painted next to its base: after it when the producer writes
    logical order (CoreText), before it when the producer writes right-to-left
    clusters in visual order (HarfBuzz). Where a mark lands horizontally is
    not used, because producers place marks with anchor offsets.
    """

    marks = {id(glyph) for glyph in glyphs if all(unicodedata.bidirectional(c) == "NSM" for c in glyph.text)}
    if not marks:
        return glyphs
    by_order = sorted(glyphs, key=lambda glyph: glyph.order)

    def base(candidates: list[_PdfGlyph]) -> _PdfGlyph | None:
        return next((other for other in candidates if id(other) not in marks and not other.text.isspace()), None)

    for position, glyph in enumerate(by_order):
        if id(glyph) not in marks:
            continue
        before = base(list(reversed(by_order[max(0, position - 4):position])))
        after = base(by_order[position + 1:position + 5])
        if before is None or after is None:
            host = before or after
        else:
            advancing_right = (after.left + after.right) > (before.left + before.right)
            host = after if advancing_right and _pdf_rtl_mark(glyph.text) else before
        if host is None or abs(host.baseline - glyph.baseline) > max(host.size, glyph.size):
            raise _PdfLogicalOrderUnavailable("combining mark without a base glyph")
        host.text += glyph.text
    return [glyph for glyph in glyphs if id(glyph) not in marks]


def _pdf_rtl_mark(text: str) -> bool:
    return any(0x0591 <= ord(c) <= 0x05C7 or 0x0610 <= ord(c) <= 0x061A or 0x064B <= ord(c) <= 0x065F
               or ord(c) == 0x0670 or 0x06D6 <= ord(c) <= 0x06ED or 0x08D3 <= ord(c) <= 0x08FF for c in text)


def _pdf_page_logical_text(page: object, reader: object, *, limit: int) -> str:
    glyphs = _pdf_attach_marks(_pdf_page_glyphs(page, reader, limit=limit))
    # Lines follow the producer's paint order, exactly as pypdf's own output
    # does: a new line starts when the next painted glyph leaves the current
    # baseline. Only the order *within* a line is rebuilt from geometry, so
    # column and block order are no different from the existing extractor.
    lines: list[list[_PdfGlyph]] = []
    for glyph in sorted(glyphs, key=lambda item: item.order):
        if lines and abs(lines[-1][0].baseline - glyph.baseline) <= _PDF_LINE_TOLERANCE_EM * max(lines[-1][0].size, glyph.size):
            lines[-1].append(glyph)
        else:
            lines.append([glyph])
    rtl = sum(1 for glyph in glyphs if _pdf_bidi_class(glyph.text) in _PDF_RTL_BIDI)
    ltr = sum(1 for glyph in glyphs if _pdf_bidi_class(glyph.text) == "L")
    output: list[str] = []
    for line in lines:
        line.sort(key=lambda glyph: ((glyph.left + glyph.right) / 2, glyph.order))
        units: list[str] = []
        previous: _PdfGlyph | None = None
        for glyph in line:
            if glyph.text.isspace():
                if units and units[-1] != " ":
                    units.append(" ")
                previous = glyph
                continue
            if (previous is not None and units and units[-1] != " "
                    and glyph.left - previous.right > _PDF_WORD_GAP_EM * max(glyph.size, previous.size)):
                units.append(" ")
            units.append(glyph.text)
            previous = glyph
        while units and units[-1] == " ":
            units.pop()
        while units and units[0] == " ":
            units.pop(0)
        if units:
            output.append(_pdf_visual_line_to_logical(units, page_prefers_rtl=rtl >= ltr))
    return "\n".join(output)


def _pdf_has_rtl(text: str) -> bool:
    return any(unicodedata.bidirectional(character) in _PDF_RTL_BIDI for character in text)

# --- END logical-order PDF text -----------------------------------------------


def _pdf_rtl_page_text(page: object, reader: object, *, extracted_by_pypdf: str) -> str:
    """Logical-order text for a page on which pypdf found right-to-left text."""

    try:
        text = _pdf_page_logical_text(page, reader, limit=MAX_EXTRACTED_CHARACTERS).strip()
    except DocumentExtractionRejected:
        raise
    except Exception:  # unmodelled geometry or a parser edge pypdf tolerated
        text = ""
    if text:
        return text
    # pypdf's own right-to-left ordering is the defect repaired above. Without
    # a verified logical order a page that carries numbers must not pass.
    if _NUMERIC_LEXEME.search(extracted_by_pypdf):
        raise _quality_uncertain()
    return extracted_by_pypdf


def _structurally_empty_pdf_page(page: object, reader: object) -> bool:
    """Prove absence of visible content; never infer blankness from failed OCR."""
    try:
        from pypdf.generic import ContentStream

        # LastModified/PieceInfo are non-rendering producer metadata.
        allowed = {"/Type", "/Parent", "/Resources", "/MediaBox", "/Contents",
                   "/CropBox", "/Rotate", "/Tabs", "/LastModified", "/PieceInfo"}
        if set(page.keys()) - allowed:
            return False
        resources = page.get("/Resources", {})
        resources = resources.get_object() if hasattr(resources, "get_object") else resources
        if not isinstance(resources, Mapping) or resources:
            return False
        stream = page.get_contents()
        return stream is None or not ContentStream(stream, reader).operations
    except Exception:
        return False


def load_pdf_documents(source: str) -> list[Document]:
    """Extract PDF text; preserve proven blank versos without attempting OCR."""

    quality_deadline = monotonic() + PDF_QUALITY_TIMEOUT_SECONDS
    path = Path(source)
    _require_regular_bounded_file(path)
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        page_count = len(reader.pages)
    except Exception as error:
        raise DocumentExtractionRejected("PDF could not be read safely", code="extraction_invalid_document") from error
    if not page_count or page_count > MAX_PDF_PAGES:
        raise DocumentExtractionRejected("PDF exceeds MAX_PDF_PAGES", code="extraction_resource_limit")
    note_extraction(page_count=page_count)

    # Do not materialize every page or decode every text stream before the
    # document character limit can stop extraction. The PDF parser itself is
    # still in-process; worker isolation remains the residual hardening
    # boundary for hostile compressed/object streams.
    extracted: list[str] = []
    total = 0
    for index in range(page_count):
        text = (reader.pages[index].extract_text() or "").strip()
        if text and _pdf_has_rtl(text):
            text = _pdf_rtl_page_text(reader.pages[index], reader, extracted_by_pypdf=text)
        if text:
            total += len(text)
            if total > MAX_EXTRACTED_CHARACTERS:
                raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
        extracted.append(text)
    _check_arabic_pdf_quality(path, extracted, deadline=quality_deadline)
    decorative_blank_indices = {
        index for index, text in enumerate(extracted)
        if not text and (
            _decorative_pdf_full_page_fill(reader.pages[index], reader)
            or (any(extracted) and _structurally_empty_pdf_page(reader.pages[index], reader))
        )
    }
    blank_indices = [index for index, text in enumerate(extracted) if not text and index not in decorative_blank_indices]
    picture_pages: set[int] = set()
    capability: OcrCapabilities | None = None
    if blank_indices:
        capability = require_ocr_capabilities()
        started_at = monotonic()
        note_extraction(ocr_page_count=len(blank_indices), ocr_started_at=datetime.now(UTC))
        with tempfile.TemporaryDirectory(prefix="rag-pdf-ocr-") as directory:
            temporary = Path(directory)
            for index in blank_indices:
                _page_pixels(reader.pages[index])
                image_prefix = temporary / f"page-{index + 1}"
                _run_checked(
                    [
                        capability.renderer,
                        "-f",
                        str(index + 1),
                        "-l",
                        str(index + 1),
                        "-r",
                        "200",
                        "-png",
                        "-singlefile",
                        str(path),
                        str(image_prefix),
                    ],
                    timeout=_ocr_command_timeout(started_at=started_at),
                    failure="PDF rendering for OCR failed",
                )
                image_path = image_prefix.with_suffix(".png")
                if not image_path.is_file() or image_path.stat().st_size > MAX_OCR_RENDERED_BYTES:
                    raise DocumentExtractionRejected("PDF OCR rendering exceeded safety limit", code="extraction_resource_limit")
                if PDF_PICTURE_PAGES == "skip":
                    # Confident words only, as for slide pictures: a photo
                    # page adds nothing rather than invented letters.
                    ocr_settings = SlideImageOcrSettings.from_environment()
                    prepared = png_for_ocr(image_path.read_bytes(), min_pixels=1, max_pixels=MAX_OCR_PAGE_PIXELS)
                    if prepared is not None:
                        image_path.write_bytes(prepared)
                    recognized = _confident_ocr(
                        capability.tesseract, image_path, capability.languages,
                        min_words=ocr_settings.page_min_words, started_at=started_at, failure="PDF OCR failed",
                    )
                    if not recognized:
                        picture_pages.add(index)
                        continue
                else:
                    recognized = _run_checked(
                        [capability.tesseract, str(image_path), "stdout", "-l", "+".join(capability.languages), "--psm", "3"],
                        timeout=_ocr_command_timeout(started_at=started_at),
                        failure="PDF OCR failed",
                    ).stdout.strip()
                if not recognized:
                    raise DocumentExtractionRejected("PDF OCR did not extract text from every scanned page", code="extraction_invalid_document")
                total += len(recognized)
                if total > MAX_EXTRACTED_CHARACTERS:
                    raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
                extracted[index] = recognized
        note_extraction(ocr_ended_at=datetime.now(UTC))

    documents: list[Document] = []
    for page_index, text in enumerate(extracted):
        if page_index in picture_pages:
            continue
        if not text and page_index not in decorative_blank_indices:
            raise DocumentExtractionRejected("PDF did not contain indexable text on every page", code="extraction_invalid_document")
        documents.append(Document(page_content=text, metadata={"source": str(path), "page": page_index}))
    if not any(document.page_content for document in documents):
        raise DocumentExtractionRejected("PDF did not contain indexable text", code="extraction_invalid_document")
    return documents


# --- M13 T12: tolerant extraction for LMS content (decisions ق-J, ق-K) -------
#
# The LMS sync runs every lesson file through the same loaders as an upload
# (decision ق-I), but an LMS file is not refused for one bad page.  A page
# whose text is missing (an image-only slide or scan: there is no OCR for LMS
# content, ق-J), uncertain (the Arabic cross-parser gate above), or unreadable
# (the checks in ``page_readability_issue``) is left out of the index and its
# reason recorded; the file is refused, as ``extraction_needs_review``, only
# when too little readable text is left.  Uploads never reach this code:
# ``ClaimedIndexContext.extraction_policy`` is ``lms_tolerant`` only for a
# resource that carries an ``lms_source_key``.
#
# The thresholds are deliberately lenient (medical slides are dense with
# numbers, units and abbreviations) and are to be tuned on the real lecture
# files and the Arabic fixtures (T17/T24).

#: Why a page of an LMS file was left out.  A closed vocabulary: traces and
#: the extraction manifest carry these, never the page text.
LMS_PAGE_SKIP_REASONS = frozenset({
    "no_text", "quality_uncertain", "unreadable_page", "replacement_character", "too_short",
    "low_letter_ratio", "mojibake", "presentation_forms", "low_word_ratio",
})
MIN_READABLE_PAGE_LETTERS = 15
MIN_PAGE_LETTER_RATIO = 0.35
MIN_PAGE_WORD_RATIO = 0.3
MAX_PRESENTATION_FORM_RATIO = 0.1
MIN_MOJIBAKE_PAIRS = 3
MIN_FILE_READABLE_LETTERS = 100
MIN_FILE_READABLE_PAGE_FRACTION = 0.1
LMS_NEEDS_REVIEW_CODE = "extraction_needs_review"

_PRESENTATION_FORM = re.compile("[\ufb50-\ufdff\ufe70-\ufefe]")
# UTF-8 read as Latin-1/CP1252: a lead byte shown as one of these letters,
# followed by a continuation byte shown as a C1 control or Latin-1 symbol.
_MOJIBAKE_PAIR = re.compile("[\u00c2\u00c3\u00d8\u00d9\u00da\u00db][\u0080-\u00bf]")


@dataclass(frozen=True, slots=True)
class SkippedPage:
    """One page (0-based) an LMS extraction left out, and why."""

    page: int
    reason: str


@dataclass(frozen=True, slots=True)
class TolerantExtraction:
    """The readable pages of one LMS file and the pages left out."""

    documents: list[Document]
    skipped: tuple[SkippedPage, ...]
    page_count: int


def _is_word(token: str) -> bool:
    letters = sum(1 for character in token if character.isalpha())
    return letters >= 2 and letters / len(token) >= 0.6


def page_readability_issue(text: str) -> str | None:
    """The reason a page's extracted text is not acceptable, or ``None``.

    Checks, in order: no U+FFFD replacement character; at least
    ``MIN_READABLE_PAGE_LETTERS`` letters; letters are at least
    ``MIN_PAGE_LETTER_RATIO`` of the visible characters; no run of UTF-8
    mojibake; Arabic presentation forms (a sign of an extractor that copied
    glyphs, not letters) are at most ``MAX_PRESENTATION_FORM_RATIO`` of the
    Arabic letters; and at least ``MIN_PAGE_WORD_RATIO`` of the tokens are
    words (two or more letters, mostly letters).  Pure and deterministic.
    """

    if "\ufffd" in text:
        return "replacement_character"
    letters = sum(1 for character in text if character.isalpha())
    if letters < MIN_READABLE_PAGE_LETTERS:
        return "too_short"
    visible = sum(1 for character in text if not character.isspace())
    if letters / visible < MIN_PAGE_LETTER_RATIO:
        return "low_letter_ratio"
    if len(_MOJIBAKE_PAIR.findall(text)) >= MIN_MOJIBAKE_PAIRS:
        return "mojibake"
    presentation = len(_PRESENTATION_FORM.findall(text))
    if presentation:
        arabic = len(_ARABIC_LETTER.findall(text))
        if presentation / (arabic + presentation) > MAX_PRESENTATION_FORM_RATIO:
            return "presentation_forms"
    tokens = text.split()
    if sum(1 for token in tokens if _is_word(token)) / len(tokens) < MIN_PAGE_WORD_RATIO:
        return "low_word_ratio"
    return None


def _tolerant_result(documents: list[Document], skipped: dict[int, str], page_count: int) -> TolerantExtraction:
    pages = tuple(SkippedPage(page=index, reason=reason) for index, reason in sorted(skipped.items()))
    letters = sum(1 for document in documents for character in document.page_content if character.isalpha())
    # The letter floor guards a file that is *mostly* unreadable (a scan with
    # a typed title page).  A file every page of which passed the page check is
    # read in full however short it is: a two-slide deck of 90 letters was
    # refused as needs_review on the real bench (T17) while a 7-letter lesson
    # body was indexed.  ``MIN_READABLE_PAGE_LETTERS`` still bounds each page.
    if (
        not documents
        or (skipped and letters < MIN_FILE_READABLE_LETTERS)
        or len(documents) / page_count < MIN_FILE_READABLE_PAGE_FRACTION
    ):
        error = DocumentExtractionRejected("LMS file has too little readable text", code=LMS_NEEDS_REVIEW_CODE)
        error.skipped_pages = pages
        raise error
    return TolerantExtraction(documents=documents, skipped=pages, page_count=page_count)


def load_pdf_documents_tolerant(source: str) -> TolerantExtraction:
    """``load_pdf_documents`` for LMS content: leave out pages, never OCR.

    The same reader, logical-order repair, Arabic cross-parser gate and
    resource limits as the strict loader.  A page the gate cannot confirm, a
    page with no text layer (no OCR, decision ق-J), a page the parser cannot
    read, and a page ``page_readability_issue`` refuses are each left out with
    their reason.  The resource limits still refuse the whole file: a parser
    limit (``LimitReachedError``, a decompression bomb), ``RecursionError``
    and ``MemoryError`` on any page are ``extraction_resource_limit`` for the
    file, and a missing capability (``DocumentExtractionUnavailable``) is
    never mistaken for an unreadable page.  Only the known per-page parse
    errors (``PyPdfError`` and the plain value/lookup/decode errors pypdf
    raises on a malformed page) leave a page out; anything else fails the
    file as it would in the strict loader.
    """

    quality_deadline = monotonic() + PDF_QUALITY_TIMEOUT_SECONDS
    path = Path(source)
    _require_regular_bounded_file(path)
    try:
        from pypdf import PdfReader
        from pypdf.errors import LimitReachedError, PyPdfError

        reader = PdfReader(str(path))
        page_count = len(reader.pages)
    except Exception as error:
        raise DocumentExtractionRejected("PDF could not be read safely", code="extraction_invalid_document") from error
    if not page_count or page_count > MAX_PDF_PAGES:
        raise DocumentExtractionRejected("PDF exceeds MAX_PDF_PAGES", code="extraction_resource_limit")
    note_extraction(page_count=page_count)
    page_parse_errors = (
        PyPdfError, KeyError, IndexError, ValueError, TypeError, AttributeError, ZeroDivisionError,
        struct.error, zlib.error,
    )
    extracted: list[str] = []
    skipped: dict[int, str] = {}
    total = 0
    for index in range(page_count):
        try:
            text = (reader.pages[index].extract_text() or "").strip()
            if text and _pdf_has_rtl(text):
                text = _pdf_rtl_page_text(reader.pages[index], reader, extracted_by_pypdf=text)
        except DocumentExtractionRejected as error:
            if error.code != "extraction_quality_uncertain":
                raise
            skipped[index], text = "quality_uncertain", ""
        except DocumentExtractionUnavailable:
            raise
        except (LimitReachedError, RecursionError, MemoryError) as error:
            # Before the per-page catch below: ``LimitReachedError`` is a
            # ``PyPdfError``.  A hostile file is refused whole, never parsed on.
            raise DocumentExtractionRejected(
                "PDF page exceeds a parser resource limit", code="extraction_resource_limit",
            ) from error
        except page_parse_errors:
            skipped[index], text = "unreadable_page", ""
        if text:
            total += len(text)
            if total > MAX_EXTRACTED_CHARACTERS:
                raise DocumentExtractionRejected("Extracted document exceeds MAX_EXTRACTED_CHARACTERS", code="extraction_resource_limit")
        extracted.append(text)
    for index in _arabic_pdf_quality_failures(path, extracted, deadline=quality_deadline, stop_at_first=False):
        skipped.setdefault(index, "quality_uncertain")
    documents: list[Document] = []
    for index, text in enumerate(extracted):
        if index in skipped:
            continue
        reason = "no_text" if not text else page_readability_issue(text)
        if reason is not None:
            skipped[index] = reason
            continue
        documents.append(Document(page_content=text, metadata={"source": str(path), "page": index}))
    return _tolerant_result(documents, skipped, page_count)


def _load_presentation_tolerant(source: str, kind: str) -> TolerantExtraction:
    path = Path(source)
    _require_regular_bounded_file(path)
    slides = _pptx_slides(path) if kind == "pptx" else _ppt_slides(path)
    if not slides:
        raise DocumentExtractionRejected(f"{kind.upper()} did not contain indexable text", code="extraction_invalid_document")
    documents, skipped = _presentation_documents(path, slides, kind)
    readable: list[Document] = []
    for document in documents:
        reason = page_readability_issue(document.page_content)
        if reason is not None:
            skipped[document.metadata["slide"]] = reason
            continue
        readable.append(document)
    return _tolerant_result(readable, skipped, len(slides))


def load_pptx_documents_tolerant(source: str) -> TolerantExtraction:
    """``load_pptx_documents`` for LMS content: unreadable slides are left out."""

    return _load_presentation_tolerant(source, "pptx")


def load_ppt_documents_tolerant(source: str) -> TolerantExtraction:
    """``load_ppt_documents`` for LMS content: unreadable slides are left out."""

    return _load_presentation_tolerant(source, "ppt")
