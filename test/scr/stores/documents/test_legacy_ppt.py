"""The legacy ``.ppt`` reader on synthetic [MS-PPT] streams (no real lecture is committed)."""

from __future__ import annotations

from pathlib import Path
import struct
import sys
import types

import pytest

from scr.stores.documents import legacy_ppt
from scr.stores.documents.legacy_ppt import LegacyPptRejected, read_legacy_ppt

PNG = b"\x89PNG\r\n\x1a\nfake-png-bytes"


def rec(rec_type: int, body: bytes = b"", *, container: bool = False, instance: int = 0, version: int = 0) -> bytes:
    version = 0xF if container else version
    return struct.pack("<HHI", (instance << 4) | version, rec_type, len(body)) + body


def chars(text: str) -> bytes:
    return rec(0x0FA0, text.encode("utf-16-le"))


def textbox(*atoms: bytes) -> bytes:
    return rec(0xF004, rec(0xF00A, b"\0" * 8) + rec(0xF00D, rec(0x0F9F, b"\0" * 4) + b"".join(atoms), container=True), container=True)


def picture_shape(pib: int) -> bytes:
    fopt = rec(0xF00B, struct.pack("<HI", 0x4104, pib), version=3, instance=1)
    return rec(0xF004, rec(0xF00A, b"\0" * 8) + fopt, container=True)


def wordart_shape(text: str) -> bytes:
    data = text.encode("utf-16-le")
    fopt = rec(0xF00B, struct.pack("<HI", 0x80C0, len(data)) + data, version=3, instance=1)
    return rec(0xF004, rec(0xF00A, b"\0" * 8) + fopt, container=True)


def ole_shape() -> bytes:
    return rec(0xF004, rec(0xF00A, b"\0" * 8) + rec(0xF011, rec(0x0BC1, b"\0" * 4), container=True), container=True)


def drawing(*shapes: bytes) -> bytes:
    return rec(0x040C, rec(0xF002, rec(0xF003, b"".join(shapes), container=True), container=True), container=True)


def slide(*shapes: bytes, notes_id: int = 0) -> bytes:
    slide_atom = rec(0x03EF, b"\0" * 16 + struct.pack("<I", notes_id) + b"\0" * 4)
    return rec(0x03EE, slide_atom + drawing(*shapes), container=True)


def notes(*shapes: bytes) -> bytes:
    return rec(0x03F0, drawing(*shapes), container=True)


def persist_atom(persist_id: int, slide_id: int = 0) -> bytes:
    return rec(0x03F3, struct.pack("<IIiII", persist_id, 0, 0, slide_id, 0))


def build(
    slides: list[tuple[bytes, list[str]]],
    *,
    notes_blocks: list[tuple[int, bytes]] = (),
    picture: bytes | None = PNG,
    token: int = 0xE391C05F,
    loop_edit: bool = False,
) -> tuple[bytes, bytes, bytes]:
    """``PowerPoint Document``, ``Current User`` and ``Pictures`` streams.

    Persist ids: 1 = document, 2.. = slides in order, then the notes blocks.
    """

    stream = b""
    offsets: dict[int, int] = {}
    persist = 2
    slide_list = b""
    for body, outline in slides:
        offsets[persist] = len(stream)
        stream += body
        slide_list += persist_atom(persist) + b"".join(chars(text) for text in outline)
        persist += 1
    notes_list = b""
    for notes_id, body in notes_blocks:
        offsets[persist] = len(stream)
        stream += body
        notes_list += persist_atom(persist, notes_id)
        persist += 1
    pictures = b""
    bstore = b""
    if picture is not None:
        pictures = rec(0xF01E, b"\0" * 16 + b"\xff" + picture, instance=0x6E0)
        bstore = rec(0xF007, b"\0" * 28 + struct.pack("<I", 0) + b"\0" * 4)
    document = rec(0x03E8, (
        rec(0x040B, rec(0xF000, rec(0xF001, bstore, container=True), container=True), container=True)
        + rec(0x0FF0, slide_list, container=True, instance=0)
        + rec(0x0FF0, notes_list, container=True, instance=2)
    ), container=True)
    offsets[1] = len(stream)
    stream += document
    directory_offset = len(stream)
    ids = sorted(offsets)
    stream += rec(0x1772, struct.pack("<I", ids[0] | (len(ids) << 20)) + b"".join(struct.pack("<I", offsets[i]) for i in ids))
    edit_offset = len(stream)
    last_edit = edit_offset if loop_edit else 0
    stream += rec(0x0FF5, struct.pack("<IHBBIIIIHH", 0, 0, 0, 3, last_edit, directory_offset, 1, persist, 1, 0))
    current_user = rec(0x0FF6, struct.pack("<III", 0x14, token, edit_offset) + b"\0" * 8)
    return stream, current_user, pictures


class _FakeOle:
    def __init__(self, streams: dict[str, bytes]) -> None:
        self.streams = streams

    def __enter__(self) -> "_FakeOle":
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def exists(self, name: str) -> bool:
        return name in self.streams

    def openstream(self, name: str):
        data = self.streams[name]
        return types.SimpleNamespace(read=lambda: data)


@pytest.fixture
def ole(monkeypatch: pytest.MonkeyPatch):
    holder: dict[str, dict[str, bytes]] = {}

    def install(document: bytes, current_user: bytes, pictures: bytes) -> None:
        holder["streams"] = {"PowerPoint Document": document, "Current User": current_user}
        if pictures:
            holder["streams"]["Pictures"] = pictures

    fake = types.SimpleNamespace(isOleFile=lambda _path: True, OleFileIO=lambda _path: _FakeOle(holder["streams"]))
    monkeypatch.setitem(sys.modules, "olefile", fake)
    return install


def test_slides_come_in_show_order_with_placeholder_text_first(ole) -> None:
    ole(*build([
        (slide(textbox(chars("Textbox one"))), ["Title one"]),
        (slide(textbox(chars("Textbox two"))), ["Title two", "Body\rline two"]),
    ]))

    slides = read_legacy_ppt(Path("deck.ppt"))

    assert [s.texts for s in slides] == [["Title one", "Textbox one"], ["Title two", "Body\nline two", "Textbox two"]]


def test_pictures_metafiles_and_ole_objects(ole) -> None:
    ole(*build([(slide(textbox(chars("Figure")), picture_shape(1), ole_shape(), picture_shape(9)), [])]))

    (only,) = read_legacy_ppt(Path("deck.ppt"))

    assert [(p.media_type, p.data) for p in only.pictures] == [("image/png", PNG)]
    assert only.visuals_omitted == 1  # the OLE object; pib 9 names no picture


def test_speaker_notes_and_wordart_and_the_slide_number_placeholder(ole) -> None:
    ole(*build(
        [(slide(textbox(chars("Body")), wordart_shape("Chitin"), notes_id=7), ["*"])],
        notes_blocks=[(7, notes(textbox(chars("Say this aloud")), textbox(chars("*"))))],
    ))

    (only,) = read_legacy_ppt(Path("deck.ppt"))

    assert only.texts == ["Body", "Chitin"]
    assert only.notes == ["Say this aloud"]


def test_an_encrypted_presentation_is_refused(ole) -> None:
    ole(*build([(slide(), ["x"])], token=0xF3D1C4DF))
    with pytest.raises(LegacyPptRejected) as raised:
        read_legacy_ppt(Path("deck.ppt"))
    assert raised.value.code == "extraction_unsupported_content"


def test_a_looping_edit_chain_is_refused(ole) -> None:
    ole(*build([(slide(), ["x"])], loop_edit=True))
    with pytest.raises(LegacyPptRejected, match="loops"):
        read_legacy_ppt(Path("deck.ppt"))


def test_a_truncated_stream_is_refused(ole) -> None:
    document, user, pictures = build([(slide(textbox(chars("x"))), [])])
    ole(document[:-12], user, pictures)
    with pytest.raises(LegacyPptRejected):
        read_legacy_ppt(Path("deck.ppt"))


def test_a_file_that_is_not_ole_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "olefile", types.SimpleNamespace(isOleFile=lambda _path: False))
    with pytest.raises(LegacyPptRejected, match="not an OLE"):
        read_legacy_ppt(Path("deck.ppt"))


def test_the_router_reads_a_ppt_through_the_presentation_loader(ole, tmp_path, monkeypatch) -> None:
    from scr.stores.documents import extraction
    from scr.stores.documents.loader_router import DocumentLoaderRouter, InputKind

    ole(*build([(slide(textbox(chars("Snell's law"))), ["Refraction"])]))
    monkeypatch.setenv("RAG_SLIDE_IMAGE_OCR_ENABLED", "false")
    source = tmp_path / "lecture.ppt"
    source.write_bytes(legacy_ppt.OLE_SIGNATURE + b"\0" * 64)
    router = DocumentLoaderRouter()

    assert router.detect(source=str(source)) is InputKind.PPT
    (document,) = router.load(kind=InputKind.PPT, source=str(source))
    assert document.page_content == "Refraction\nSnell's law"
    assert document.metadata["format"] == "ppt"
    assert document.metadata["extraction_policy"] == extraction.PRESENTATION_EXTRACTION_POLICY
