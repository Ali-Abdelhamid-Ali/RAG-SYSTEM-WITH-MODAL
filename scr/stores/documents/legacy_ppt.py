"""Read a legacy binary PowerPoint (``.ppt``, PowerPoint 97-2003) without an office suite.

The file is an OLE compound file.  Its ``PowerPoint Document`` stream is a tree
of records ([MS-PPT] 2.3): an 8-byte header (``recVer``/``recInstance``,
``recType``, ``recLen``), where ``recVer == 0xF`` marks a container.

Slides are found the way PowerPoint finds them, never by scanning bytes:

* ``Current User`` -> ``offsetToCurrentEdit`` -> the newest ``UserEditAtom``;
* the ``UserEditAtom`` chain (newest first) -> ``PersistDirectoryAtom`` entries
  map persist ids to stream offsets (a newer edit wins, so an older saved copy
  of a slide is never read);
* ``docPersistIdRef`` -> ``DocumentContainer`` -> ``SlideListWithText``
  (instance 0) -> one ``SlidePersistAtom`` per slide, in show order.
* a slide's ``SlideAtom.notesIdRef`` -> the ``SlidePersistAtom`` of
  ``SlideListWithText`` instance 2 whose ``slideId`` is that notes id ->
  its ``NotesContainer``, whose text boxes are the speaker notes.

A slide's text is every ``OfficeArtClientTextbox`` in its drawing, in drawing
order: either its own ``TextCharsAtom``/``TextBytesAtom``, or an
``OutlineTextRefAtom`` pointing at the slide's placeholder text in
``SlideListWithText``.  Masters, layouts and notes are never read, like the
PPTX loader.  Pictures are the shapes whose ``pib`` property names a ``BSE`` in
the document's ``OfficeArtBStoreContainer``; their bytes come from the
``Pictures`` stream.  Raster pictures (JPEG, PNG, DIB, TIFF) are returned for
OCR; metafiles (EMF, WMF, PICT) and embedded OLE objects (for example
equations) are only counted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import struct
from pathlib import Path

__all__ = [
    "LegacyPptRejected",
    "LegacySlide",
    "SlidePicture",
    "read_legacy_ppt",
    "OLE_SIGNATURE",
]

#: The first eight bytes of every OLE compound file.
OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")

# [MS-PPT] record types used here.
_RT_DOCUMENT = 0x03E8
_RT_SLIDE = 0x03EE
_RT_SLIDE_ATOM = 0x03EF
_RT_NOTES = 0x03F0
_RT_SLIDE_PERSIST_ATOM = 0x03F3
_RT_DRAWING = 0x040C
_RT_DRAWING_GROUP = 0x040B
_RT_EX_OBJ_REF_ATOM = 0x0BC1
_RT_OUTLINE_TEXT_REF_ATOM = 0x0F9E
_RT_TEXT_HEADER_ATOM = 0x0F9F
_RT_TEXT_CHARS_ATOM = 0x0FA0
_RT_TEXT_BYTES_ATOM = 0x0FA8
_RT_SLIDE_LIST_WITH_TEXT = 0x0FF0
_RT_USER_EDIT_ATOM = 0x0FF5
_RT_PERSIST_DIRECTORY_ATOM = 0x1772
# [MS-ODRAW] record types.
_RT_DGG_CONTAINER = 0xF000
_RT_BSTORE_CONTAINER = 0xF001
_RT_SP_CONTAINER = 0xF004
_RT_BSE = 0xF007
_RT_FSP = 0xF00A
_RT_FOPT = 0xF00B
_RT_CLIENT_TEXTBOX = 0xF00D
_RT_CLIENT_DATA = 0xF011
_RT_BLIP_FIRST = 0xF018
_RT_BLIP_LAST = 0xF117

_PID_PIB = 0x0104
#: WordArt text (``gtextUNICODE``), a complex property of the shape.
_PID_GTEXT_UNICODE = 0x00C0
_CURRENT_USER_TOKEN = 0xE391C05F
_CURRENT_USER_TOKEN_ENCRYPTED = 0xF3D1C4DF

#: Blip record type -> (media type, the recInstance values with one UID).
_RASTER_BLIPS: dict[int, tuple[str, frozenset[int]]] = {
    0xF01D: ("image/jpeg", frozenset({0x46A, 0x6E2})),
    0xF02A: ("image/jpeg", frozenset({0x46A, 0x6E2})),
    0xF01E: ("image/png", frozenset({0x6E0})),
    0xF01F: ("image/bmp", frozenset({0x7A8})),
    0xF029: ("image/tiff", frozenset({0x6E4})),
}

#: Bounds against a hostile file: records walked, nesting depth, edit chain.
MAX_RECORDS = 500_000
MAX_DEPTH = 32
MAX_EDITS = 10_000


class LegacyPptRejected(ValueError):
    """The file is not a readable, unencrypted legacy presentation."""

    def __init__(self, message: str, *, code: str = "extraction_invalid_document") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class SlidePicture:
    media_type: str
    data: bytes


@dataclass(slots=True)
class LegacySlide:
    """One slide in show order: its texts in drawing order and its pictures."""

    index: int
    texts: list[str] = field(default_factory=list)
    pictures: list[SlidePicture] = field(default_factory=list)
    #: Metafile pictures and embedded OLE objects: shown, never read.
    visuals_omitted: int = 0
    #: The speaker notes the lecturer wrote under the slide.
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Record:
    offset: int
    rec_type: int
    instance: int
    container: bool
    body: int
    end: int


class _Stream:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.walked = 0

    def header(self, offset: int) -> _Record:
        if offset < 0 or offset + 8 > len(self.data):
            raise LegacyPptRejected("PPT record lies outside its stream")
        version_instance, rec_type, length = struct.unpack_from("<HHI", self.data, offset)
        end = offset + 8 + length
        if end > len(self.data):
            raise LegacyPptRejected("PPT record is truncated")
        self.walked += 1
        if self.walked > MAX_RECORDS:
            raise LegacyPptRejected("PPT has too many records", code="extraction_resource_limit")
        return _Record(offset, rec_type, version_instance >> 4, version_instance & 0xF == 0xF, offset + 8, end)

    def children(self, record: _Record) -> list[_Record]:
        out: list[_Record] = []
        offset = record.body
        while offset + 8 <= record.end:
            child = self.header(offset)
            if child.end > record.end:
                raise LegacyPptRejected("PPT record overruns its container")
            out.append(child)
            offset = child.end
        return out

    def walk(self, record: _Record, depth: int = 0):
        """Depth-first, document order."""

        if depth > MAX_DEPTH:
            raise LegacyPptRejected("PPT records nest too deeply", code="extraction_resource_limit")
        yield record
        if record.container:
            for child in self.children(record):
                yield from self.walk(child, depth + 1)


def _u32(data: bytes, offset: int) -> int:
    if offset + 4 > len(data):
        raise LegacyPptRejected("PPT atom is too short")
    return struct.unpack_from("<I", data, offset)[0]


def _persist_offsets(stream: _Stream, first_edit: int) -> tuple[dict[int, int], int]:
    """persist id -> offset, newest edit first; and the newest ``docPersistIdRef``."""

    offsets: dict[int, int] = {}
    document_ref: int | None = None
    seen: set[int] = set()
    edit_offset = first_edit
    while edit_offset:
        if edit_offset in seen or len(seen) >= MAX_EDITS:
            raise LegacyPptRejected("PPT edit chain loops")
        seen.add(edit_offset)
        edit = stream.header(edit_offset)
        if edit.rec_type != _RT_USER_EDIT_ATOM:
            raise LegacyPptRejected("PPT edit chain does not point at a UserEditAtom")
        data = stream.data
        last_edit = _u32(data, edit.body + 8)
        directory_offset = _u32(data, edit.body + 12)
        if document_ref is None:
            document_ref = _u32(data, edit.body + 16)
        directory = stream.header(directory_offset)
        if directory.rec_type != _RT_PERSIST_DIRECTORY_ATOM:
            raise LegacyPptRejected("PPT edit does not point at a PersistDirectoryAtom")
        cursor = directory.body
        while cursor + 4 <= directory.end:
            entry = _u32(data, cursor)
            first_id, count = entry & 0xFFFFF, entry >> 20
            cursor += 4
            for step in range(count):
                offsets.setdefault(first_id + step, _u32(data, cursor))
                cursor += 4
        edit_offset = last_edit
    if document_ref is None:
        raise LegacyPptRejected("PPT has no document")
    return offsets, document_ref


def _text(stream: _Stream, atom: _Record) -> str:
    raw = stream.data[atom.body:atom.end]
    text = raw.decode("utf-16-le", errors="replace") if atom.rec_type == _RT_TEXT_CHARS_ATOM else raw.decode("cp1252", errors="replace")
    # \r ends a paragraph, \v is a soft line break; other controls are field codes.
    text = text.replace("\r", "\n").replace("\x0b", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 0x20).strip()
    # A lone "*" is the slide-number field's placeholder, not content.
    return "" if text == "*" else text


def _blip(pictures: bytes, offset: int) -> SlidePicture | None:
    """A raster blip at ``offset`` of the ``Pictures`` stream; ``None`` for a metafile."""

    if offset < 0 or offset + 8 > len(pictures):
        return None
    version_instance, rec_type, length = struct.unpack_from("<HHI", pictures, offset)
    instance = version_instance >> 4
    end = offset + 8 + length
    if rec_type not in _RASTER_BLIPS or end > len(pictures):
        return None
    media_type, single_uid = _RASTER_BLIPS[rec_type]
    header = 16 if instance in single_uid else 32
    start = offset + 8 + header + 1  # UID(s), then the one-byte tag
    if start >= end:
        return None
    return SlidePicture(media_type, pictures[start:end])


def _bstore(stream: _Stream, document: _Record, pictures: bytes) -> list[SlidePicture | None]:
    """The document's picture table, 1-based by ``pib``; ``None`` where not raster."""

    table: list[SlidePicture | None] = []
    group = next((c for c in stream.children(document) if c.rec_type == _RT_DRAWING_GROUP), None)
    if group is None:
        return table
    dgg = next((c for c in stream.children(group) if c.rec_type == _RT_DGG_CONTAINER), None)
    store = None if dgg is None else next((c for c in stream.children(dgg) if c.rec_type == _RT_BSTORE_CONTAINER), None)
    if store is None:
        return table
    for bse in stream.children(store):
        if bse.rec_type != _RT_BSE:
            table.append(None)
            continue
        # BSE: btWin32, btMacOS, rgbUid[16], tag(2), size(4), cRef(4), foDelay(4), ...
        delay = _u32(stream.data, bse.body + 28) if bse.body + 32 <= bse.end else -1
        embedded = bse.body + 36
        if bse.end > embedded + 8:  # the blip is stored inside the BSE
            table.append(_blip(stream.data[embedded:bse.end], 0))
        else:
            table.append(_blip(pictures, delay))
    return table


def _wordart_text(stream: _Stream, fopt: _Record) -> str:
    """The WordArt text of a shape: complex property data follows the property table in order."""

    data = stream.data
    complex_at = fopt.body + 6 * fopt.instance
    for index in range(fopt.instance):
        offset = fopt.body + 6 * index
        if offset + 6 > fopt.end:
            break
        opid, value = struct.unpack_from("<HI", data, offset)
        if not opid & 0x8000:
            continue
        if opid & 0x3FFF == _PID_GTEXT_UNICODE and complex_at + value <= fopt.end:
            raw = data[complex_at:complex_at + value].decode("utf-16-le", errors="replace")
            return "".join(ch for ch in raw.replace("\r", "\n") if ch == "\n" or ord(ch) >= 0x20).strip()
        complex_at += value
    return ""


def _picture_ref(stream: _Stream, fopt: _Record) -> int | None:
    count = fopt.instance
    data = stream.data
    for index in range(count):
        offset = fopt.body + 6 * index
        if offset + 6 > fopt.end:
            break
        opid, value = struct.unpack_from("<HI", data, offset)
        if opid & 0x3FFF == _PID_PIB and opid & 0x4000:
            return value
    return None


def _textbox_texts(stream: _Stream, drawing: _Record) -> list[str]:
    texts: list[str] = []
    for record in stream.walk(drawing):
        if record.rec_type == _RT_CLIENT_TEXTBOX:
            for atom in stream.children(record):
                if atom.rec_type in (_RT_TEXT_CHARS_ATOM, _RT_TEXT_BYTES_ATOM):
                    text = _text(stream, atom)
                    if text:
                        texts.append(text)
    return texts


def _notes(stream: _Stream, slide: _Record, notes_persist: dict[int, int], offsets: dict[int, int]) -> list[str]:
    """The slide's speaker notes; ``[]`` when it has none."""

    atom = next((c for c in stream.children(slide) if c.rec_type == _RT_SLIDE_ATOM), None)
    if atom is None or atom.body + 20 > atom.end:
        return []
    notes_id = _u32(stream.data, atom.body + 16)
    persist_ref = notes_persist.get(notes_id) if notes_id else None
    if persist_ref is None or persist_ref not in offsets:
        return []
    container = stream.header(offsets[persist_ref])
    if container.rec_type != _RT_NOTES:
        return []
    drawing = next((c for c in stream.children(container) if c.rec_type == _RT_DRAWING), None)
    return [] if drawing is None else _textbox_texts(stream, drawing)


def read_legacy_ppt(path: Path) -> list[LegacySlide]:
    """Every slide of ``path`` in show order.  Raises ``LegacyPptRejected``."""

    import olefile

    try:
        if not olefile.isOleFile(str(path)):
            raise LegacyPptRejected("PPT is not an OLE compound file")
        with olefile.OleFileIO(str(path)) as ole:
            if not ole.exists("PowerPoint Document") or not ole.exists("Current User"):
                raise LegacyPptRejected("PPT has no PowerPoint document stream")
            document_bytes = ole.openstream("PowerPoint Document").read()
            current_user = ole.openstream("Current User").read()
            pictures = ole.openstream("Pictures").read() if ole.exists("Pictures") else b""
    except LegacyPptRejected:
        raise
    except (OSError, ValueError, struct.error) as error:
        raise LegacyPptRejected("PPT could not be opened safely") from error

    if len(current_user) < 20:
        raise LegacyPptRejected("PPT current-user record is too short")
    token = _u32(current_user, 12)
    if token == _CURRENT_USER_TOKEN_ENCRYPTED:
        raise LegacyPptRejected("PPT is encrypted", code="extraction_unsupported_content")
    if token != _CURRENT_USER_TOKEN:
        raise LegacyPptRejected("PPT current-user record is invalid")

    stream = _Stream(document_bytes)
    try:
        offsets, document_ref = _persist_offsets(stream, _u32(current_user, 16))
        document = stream.header(offsets.get(document_ref, -1))
        if document.rec_type != _RT_DOCUMENT:
            raise LegacyPptRejected("PPT document reference is invalid")
        picture_table = _bstore(stream, document, pictures)

        # SlideListWithText instance 0: slides in show order, with placeholder text.
        slide_entries: list[tuple[int, list[str]]] = []
        notes_persist: dict[int, int] = {}
        for child in stream.children(document):
            if child.rec_type == _RT_SLIDE_LIST_WITH_TEXT and child.instance == 2:
                for atom in stream.children(child):
                    if atom.rec_type == _RT_SLIDE_PERSIST_ATOM and atom.body + 16 <= atom.end:
                        notes_persist[_u32(stream.data, atom.body + 12)] = _u32(stream.data, atom.body)
            if child.rec_type == _RT_SLIDE_LIST_WITH_TEXT and child.instance == 0:
                for atom in stream.children(child):
                    if atom.rec_type == _RT_SLIDE_PERSIST_ATOM:
                        slide_entries.append((_u32(stream.data, atom.body), []))
                    elif atom.rec_type in (_RT_TEXT_CHARS_ATOM, _RT_TEXT_BYTES_ATOM) and slide_entries:
                        slide_entries[-1][1].append(_text(stream, atom))

        slides: list[LegacySlide] = []
        for index, (persist_ref, outline) in enumerate(slide_entries):
            slide = LegacySlide(index=index)
            slides.append(slide)
            if persist_ref not in offsets:
                raise LegacyPptRejected("PPT slide reference is invalid")
            container = stream.header(offsets[persist_ref])
            if container.rec_type != _RT_SLIDE:
                raise LegacyPptRejected("PPT slide reference does not point at a slide")
            slide.notes = _notes(stream, container, notes_persist, offsets)
            drawing = next((c for c in stream.children(container) if c.rec_type == _RT_DRAWING), None)
            if drawing is None:
                slide.texts.extend(text for text in outline if text)
                continue
            used_outline: set[int] = set()
            drawn: list[str] = []
            for shape in stream.walk(drawing):
                if shape.rec_type != _RT_SP_CONTAINER:
                    continue
                parts = stream.children(shape)
                for part in parts:
                    if part.rec_type == _RT_CLIENT_TEXTBOX:
                        for atom in stream.children(part):
                            if atom.rec_type in (_RT_TEXT_CHARS_ATOM, _RT_TEXT_BYTES_ATOM):
                                text = _text(stream, atom)
                                if text:
                                    drawn.append(text)
                            elif atom.rec_type == _RT_OUTLINE_TEXT_REF_ATOM:
                                reference = _u32(stream.data, atom.body)
                                if 0 <= reference < len(outline) and reference not in used_outline:
                                    used_outline.add(reference)
                                    if outline[reference]:
                                        drawn.append(outline[reference])
                    elif part.rec_type == _RT_FOPT:
                        wordart = _wordart_text(stream, part)
                        if wordart:
                            drawn.append(wordart)
                        reference = _picture_ref(stream, part)
                        if reference is not None and 1 <= reference <= len(picture_table):
                            picture = picture_table[reference - 1]
                            if picture is None:
                                slide.visuals_omitted += 1
                            else:
                                slide.pictures.append(picture)
                    elif part.rec_type == _RT_CLIENT_DATA:
                        if any(atom.rec_type == _RT_EX_OBJ_REF_ATOM for atom in stream.children(part)):
                            slide.visuals_omitted += 1
            # Placeholder (title, body) text that no shape references comes
            # first: PowerPoint 97-2003 keeps it in SlideListWithText only.
            slide.texts.extend(outline[i] for i in range(len(outline)) if i not in used_outline and outline[i])
            slide.texts.extend(drawn)
    except struct.error as error:
        raise LegacyPptRejected("PPT record is malformed") from error
    return slides
