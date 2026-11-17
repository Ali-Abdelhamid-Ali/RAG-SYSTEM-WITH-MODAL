"""Tolerant extraction for LMS content (M13 T12, decisions ق-J/ق-K).

``extraction.py`` gained a tolerant path for PDF and PPTX: a page whose text is
missing, uncertain or unreadable is left out with a closed reason, and the
file is refused (``extraction_needs_review``) only when too little readable
text is left.  These tests also prove the strict path an upload takes is
unchanged: the same files still go to OCR or are refused there.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from langchain_core.documents import Document

import scr.stores.documents.extraction as extraction
from scr.stores.documents.extraction import (
    LMS_PAGE_SKIP_REASONS,
    DocumentExtractionRejected,
    DocumentExtractionUnavailable,
    TolerantExtraction,
    load_pdf_documents,
    load_pdf_documents_tolerant,
    load_pptx_documents,
    load_pptx_documents_tolerant,
    page_readability_issue,
)
from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
from scr.stores.documents.loader_router import DocumentLoaderRouter, InputKind

GOOD = (
    "The optic nerve carries visual information from the retina to the brain and "
    "its fibres cross partially at the optic chiasm."
)
GOOD_2 = (
    "Glaucoma is a progressive optic neuropathy in which raised intraocular pressure "
    "damages the retinal ganglion cells over time."
)
GARBAGE = " ".join(["x9#$%&*+=-"] * 20)
MOJIBAKE = "Ã©tude Ã¨ve Ã§a Ã¢ge Ã®le Ã´te Ã»re patients receive treatment daily"


def pdf_bytes(pages: list[str | None]) -> bytes:
    """A minimal valid PDF: one Helvetica text line per page, or an empty page for ``None``."""

    page_count = len(pages)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        ("<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * index} 0 R" for index in range(page_count))
         + f"] /Count {page_count} >>").encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for index, text in enumerate(pages):
        if text is None:
            stream = b""
        else:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = b"BT /F1 9 Tf 20 720 Td (" + escaped.encode("cp1252") + b") Tj ET"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 3 0 R >> >> /MediaBox [0 0 612 792] "
            f"/Contents {5 + 2 * index} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


def pptx_bytes(slides: list[str | None], *, picture_on: tuple[int, ...] = ()) -> bytes:
    """A PPTX with one text box per slide (``None`` = no text), plus a picture on the given slides."""

    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    layout = presentation.slide_layouts[6]
    for index, text in enumerate(slides):
        slide = presentation.slides.add_slide(layout)
        if text is not None:
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(2)).text_frame.text = text
        if index in picture_on:
            image = BytesIO()
            Image.new("RGB", (8, 8), (200, 10, 10)).save(image, format="PNG")
            image.seek(0)
            slide.shapes.add_picture(image, Inches(1), Inches(4))
    output = BytesIO()
    presentation.save(output)
    return output.getvalue()


def _write(tmp_path: Path, name: str, content: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


@pytest.fixture
def no_ocr(monkeypatch):
    """Strict PDF extraction OCRs a page with no text layer; make OCR unavailable, deterministically."""

    def unavailable():
        raise DocumentExtractionUnavailable("OCR is not installed in this test")

    monkeypatch.setattr(extraction, "require_ocr_capabilities", unavailable)


# -- the per-page readability check -----------------------------------------


@pytest.mark.parametrize("text, reason", [
    (GOOD, None),
    ("الشبكية طبقة رقيقة من النسيج العصبي تبطن الجزء الخلفي من العين", None),
    ("Na 135-145 mmol/L and K 3.5-5.0 mmol/L are normal adult serum values", None),
    ("short title", "too_short"),
    (GOOD + " �", "replacement_character"),
    (GARBAGE, "low_letter_ratio"),
    (MOJIBAKE, "mojibake"),
    ("ﺍﻟﺸﺒﻜﺔ ﺗﺒﻄﻦ ﺍﻟﻌﻴﻦ retina", "presentation_forms"),
    ("a1 b2 c3 d4 e5 f6 g7 h8 i9 j0 k1 l2 m3 n4 o5 p6 q7 r8 s9 t0 u1 v2", "low_word_ratio"),
])
def test_page_readability(text: str, reason: str | None) -> None:
    assert page_readability_issue(text) == reason
    assert reason is None or reason in LMS_PAGE_SKIP_REASONS


# -- PDF ------------------------------------------------------------------------


def test_a_tolerant_pdf_leaves_out_the_unreadable_pages_and_keeps_the_rest(tmp_path, no_ocr) -> None:
    source = _write(tmp_path, "lecture.pdf", pdf_bytes([GOOD, None, GARBAGE, GOOD_2, MOJIBAKE]))

    loaded = load_pdf_documents_tolerant(source)

    assert isinstance(loaded, TolerantExtraction) and loaded.page_count == 5
    assert [document.metadata["page"] for document in loaded.documents] == [0, 3]
    assert "optic nerve" in loaded.documents[0].page_content
    assert [(item.page, item.reason) for item in loaded.skipped] == [
        (1, "no_text"), (2, "low_letter_ratio"), (4, "mojibake"),
    ]


def test_a_tolerant_pdf_with_too_little_readable_text_needs_review(tmp_path, no_ocr) -> None:
    source = _write(tmp_path, "scan.pdf", pdf_bytes([None, GARBAGE, None]))

    with pytest.raises(DocumentExtractionRejected) as raised:
        load_pdf_documents_tolerant(source)

    assert raised.value.code == "extraction_needs_review"
    assert [(item.page, item.reason) for item in raised.value.skipped_pages] == [
        (0, "no_text"), (1, "low_letter_ratio"), (2, "no_text"),
    ]


def test_a_short_file_whose_every_page_is_readable_is_kept(tmp_path) -> None:
    """T17: a clean two-slide deck under 100 letters is read in full, not sent to review."""

    slides = ["Heart sounds\nS1 marks the start of systole.", "Splitting\nSplitting of S2 widens on inspiration."]
    loaded = load_pptx_documents_tolerant(_write(tmp_path, "short.pptx", pptx_bytes(slides)))

    letters = sum(character.isalpha() for document in loaded.documents for character in document.page_content)
    assert letters < extraction.MIN_FILE_READABLE_LETTERS
    assert [document.metadata["slide"] for document in loaded.documents] == [0, 1] and loaded.skipped == ()


def test_a_short_readable_remainder_of_a_partly_unreadable_file_still_needs_review(tmp_path, no_ocr) -> None:
    """The letter floor still refuses a mostly unreadable file whose readable rest is short."""

    source = _write(tmp_path, "scan.pdf", pdf_bytes(["Lecture 4: anterior uveitis", None, None, None]))

    with pytest.raises(DocumentExtractionRejected) as raised:
        load_pdf_documents_tolerant(source)

    assert raised.value.code == "extraction_needs_review"
    assert [(item.page, item.reason) for item in raised.value.skipped_pages] == [
        (1, "no_text"), (2, "no_text"), (3, "no_text"),
    ]


def test_the_strict_pdf_loader_an_upload_uses_is_unchanged(tmp_path, no_ocr) -> None:
    """An upload never skips a page: the blank page still requires OCR, garbage is still kept."""

    with pytest.raises(DocumentExtractionUnavailable):
        load_pdf_documents(_write(tmp_path, "upload.pdf", pdf_bytes([GOOD, None])))
    documents = load_pdf_documents(_write(tmp_path, "garbage.pdf", pdf_bytes([GOOD, GARBAGE])))
    assert [document.metadata["page"] for document in documents] == [0, 1]
    assert all(not hasattr(document, "skipped") for document in documents)


def _failing_second_page(monkeypatch, error: BaseException) -> None:
    """Make pypdf raise ``error`` while extracting page 1 (and only page 1)."""

    from pypdf import PageObject

    original = PageObject.extract_text
    calls = {"count": 0}

    def extract_text(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PageObject, "extract_text", extract_text)


def _limit_reached() -> BaseException:
    from pypdf.errors import LimitReachedError

    return LimitReachedError("decompression limit reached")


@pytest.mark.parametrize("error_factory", [_limit_reached, lambda: RecursionError("deep"), lambda: MemoryError()])
def test_a_parser_resource_limit_on_one_page_refuses_the_whole_tolerant_pdf(tmp_path, no_ocr, monkeypatch, error_factory) -> None:
    source = _write(tmp_path, "bomb.pdf", pdf_bytes([GOOD, GOOD_2, GOOD]))
    _failing_second_page(monkeypatch, error_factory())

    with pytest.raises(DocumentExtractionRejected) as raised:
        load_pdf_documents_tolerant(source)

    assert raised.value.code == "extraction_resource_limit"


def _pdf_read_error() -> BaseException:
    from pypdf.errors import PdfReadError

    return PdfReadError("bad xref in page")


@pytest.mark.parametrize("error_factory", [_pdf_read_error, lambda: KeyError("/Contents"), lambda: ValueError("bad")])
def test_a_known_page_parse_error_leaves_out_only_that_page(tmp_path, no_ocr, monkeypatch, error_factory) -> None:
    source = _write(tmp_path, "broken-page.pdf", pdf_bytes([GOOD, GOOD_2, GOOD]))
    _failing_second_page(monkeypatch, error_factory())

    loaded = load_pdf_documents_tolerant(source)

    assert [document.metadata["page"] for document in loaded.documents] == [0, 2]
    assert [(item.page, item.reason) for item in loaded.skipped] == [(1, "unreadable_page")]


@pytest.mark.parametrize("error", [
    DocumentExtractionUnavailable("Arabic parser unavailable"), RuntimeError("not a page parse error"),
])
def test_an_unexpected_page_error_is_not_swallowed_as_an_unreadable_page(tmp_path, no_ocr, monkeypatch, error) -> None:
    source = _write(tmp_path, "odd.pdf", pdf_bytes([GOOD, GOOD_2, GOOD]))
    _failing_second_page(monkeypatch, error)

    with pytest.raises(type(error)):
        load_pdf_documents_tolerant(source)


def test_an_uncertain_arabic_page_is_left_out_by_the_tolerant_pdf_loader_only(tmp_path, monkeypatch) -> None:
    source = _write(tmp_path, "mixed.pdf", pdf_bytes([GOOD, GOOD_2]))
    monkeypatch.setattr(
        extraction, "_arabic_pdf_quality_failures",
        lambda path, texts, *, deadline, stop_at_first: [1],
    )

    loaded = load_pdf_documents_tolerant(source)
    assert [document.metadata["page"] for document in loaded.documents] == [0]
    assert [(item.page, item.reason) for item in loaded.skipped] == [(1, "quality_uncertain")]
    with pytest.raises(DocumentExtractionRejected) as raised:
        load_pdf_documents(source)
    assert raised.value.code == "extraction_quality_uncertain"


# -- PPTX -----------------------------------------------------------------------


def test_a_tolerant_pptx_reads_pictures_and_leaves_out_empty_slides(tmp_path, monkeypatch) -> None:
    source = _write(tmp_path, "slides.pptx", pptx_bytes([GOOD, None, GOOD_2, GARBAGE], picture_on=(0, 1)))
    monkeypatch.setenv("RAG_SLIDE_IMAGE_OCR_ENABLED", "true")
    monkeypatch.setattr(extraction, "require_tesseract", lambda: ("tesseract", ("eng",)))
    monkeypatch.setattr(extraction, "png_for_ocr", lambda *_args, **_kwargs: b"test image")
    picture_results = iter(["The retina contains light sensitive cells.", ""])
    monkeypatch.setattr(extraction, "_confident_ocr", lambda *_args, **_kwargs: next(picture_results))

    loaded = load_pptx_documents_tolerant(source)

    assert [document.metadata["slide"] for document in loaded.documents] == [0, 2]
    assert loaded.documents[0].page_content == GOOD + "\n[Image text]\nThe retina contains light sensitive cells."
    assert loaded.documents[0].metadata["images_with_text"] == 1
    assert [(item.page, item.reason) for item in loaded.skipped] == [(1, "no_text"), (3, "low_letter_ratio")]


def test_the_strict_pptx_loader_counts_a_picture_it_cannot_read(tmp_path, monkeypatch) -> None:
    """2026-11-16: a picture no longer refuses the deck; it is read by OCR or counted."""

    monkeypatch.setenv("RAG_SLIDE_IMAGE_OCR_ENABLED", "false")
    source = _write(tmp_path, "slides.pptx", pptx_bytes([GOOD, GOOD_2], picture_on=(1,)))

    documents = load_pptx_documents(source)
    assert [document.metadata["images"] for document in documents] == [0, 1]
    assert all(document.metadata["images_with_text"] == 0 for document in documents)


# -- the router and the ingestion graph -----------------------------------------


def test_the_graph_runs_the_tolerant_loader_only_for_the_lms_policy(tmp_path, no_ocr) -> None:
    source = _write(tmp_path, "lecture.pdf", pdf_bytes([GOOD, None, GOOD_2]))
    graph = build_document_ingestion_graph()

    tolerant = graph.invoke({
        "source": source, "content_type": "application/pdf", "requested_kind": "auto", "extraction_policy": "lms_tolerant",
    })
    assert tolerant["skipped_pages"] == [{"page": 1, "reason": "no_text"}]
    assert tolerant["source_page_count"] == 3
    assert [document.metadata["page"] for document in tolerant["normalized_documents"]] == [0, 2]

    # No policy key (every upload): the strict loader, which needs OCR here.
    with pytest.raises(DocumentExtractionUnavailable):
        graph.invoke({"source": source, "content_type": "application/pdf", "requested_kind": "auto"})
    with pytest.raises(ValueError, match="extraction policy"):
        graph.invoke({"source": source, "content_type": "application/pdf", "requested_kind": "auto", "extraction_policy": "lax"})


def test_the_router_reads_unpaginated_kinds_the_ordinary_way_under_the_lms_policy(tmp_path) -> None:
    source = _write(tmp_path, "notes.txt", (GOOD + "\n").encode())
    router = DocumentLoaderRouter()

    loaded = router.load_tolerant(kind=InputKind.TEXT, source=source)

    assert isinstance(loaded, list) and isinstance(loaded[0], Document)
    assert loaded[0].page_content.strip() == GOOD
