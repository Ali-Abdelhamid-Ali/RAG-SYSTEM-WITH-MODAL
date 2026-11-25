"""Document-loader detection and local extraction boundaries."""

from __future__ import annotations

from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document as WordDocument
from langchain_core.documents import Document
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

import scr.stores.documents.extraction as extraction
import scr.stores.documents.loader_router as loader_router
from scr.stores.documents.extraction import DocumentExtractionRejected, DocumentExtractionUnavailable, OcrCapabilities
from scr.stores.documents.loader_router import DocumentLoaderRouter, InputKind


def _blank_pdf() -> bytes:
    """Build a valid one-page PDF with no embedded text layer."""

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(obj)
        content.extend(b"\nendobj\n")
    xref_offset = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        f"trailer\n<< /Size {len(objects) + 1 / 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(content)


def _three_page_pdf_with_middle_content(
    content_stream: bytes, *, middle_resources: bytes = b"<< >>", middle_page_extra: bytes = b"",
    extra_objects: tuple[bytes, ...] = (),
) -> bytes:
    """Make text / textless-middle / text PDF pages without an OCR fixture.

    The middle page lets the loader prove that an explicitly decorative blank
    preserves the original page index until normalization.  The caller owns
    the exact content stream, so near-miss vector and image-looking streams
    can remain fail-closed in the tests below.
    """

    def stream(data: bytes) -> bytes:
        return b"<< /Length " + str(len(data)).encode() + b" >>\nstream\n" + data + b"\nendstream"

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 5 0 R 7 0 R] /Count 3 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 9 0 R >> >> /Contents 4 0 R >>",
        stream(b"BT /F1 12 Tf 72 720 Td (first anchor) Tj ET"),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources " + middle_resources
        + b" /Contents 6 0 R " + middle_page_extra + b" >>",
        stream(content_stream),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 9 0 R >> >> /Contents 8 0 R >>",
        stream(b"BT /F1 12 Tf 72 720 Td (last anchor) Tj ET"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        # Objects 10.. for the middle page's resources (an image, a profile).
        *extra_objects,
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(obj)
        content.extend(b"\nendobj\n")
    xref_offset = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(content)


_NAMED_COLOUR_RESOURCES = (
    b"<< /ColorSpace << /CS0 [/ICCBased 10 0 R] >> /ExtGState << /GS0 << /Type /ExtGState /BM /Normal"
    b" /CA 1 /ca 1 /OP false /op false /OPM 1 /SA true /SMask /None /AIS false >> >> >>"
)
#: The page keys an InDesign export carries on a solid colour section page
#: (WHO "World report on vision" 2019, page 2): producer metadata and print
#: boxes equal to the MediaBox.
_PRODUCER_PAGE_KEYS = (
    b"/LastModified (D:20191007120000+02'00') /PieceInfo << /InDesign << /LastModified (D:20191007) >> >>"
    b" /ArtBox [0 0 612 792] /BleedBox [0 0 612 792] /TrimBox [0 0 612 792] /CropBox [0 0 612 792]"
    b" /Rotate 0 /Tabs /W"
)


@pytest.mark.parametrize(
    "content_stream",
    [
        # The WHO page: a fill in a named ICC colour space via ``scn``.
        b"/CS0 cs 1 0.834 0 scn\n/GS0 gs\n0 0 612 792 re\nf",
        # Every colour operator family, inside save/restore.
        b"q /CS0 CS 0.2 0.3 0.4 SCN /CS0 cs 0.2 0.3 0.4 sc 0 0 612 792 re f Q",
        b"0.5 g 0 0 612 792 re f* 0.1 0.2 0.3 0.4 k 0 0 612 792 re F",
        b"/DeviceCMYK cs 0 0 0 1 scn 0.5 G 0 0 0 1 K 0 0 0 RG -5 -5 622 802 re f",
        # A fill a hair short of the edge is still a full-page fill.
        b"0.9 0.8 0.1 rg 1 0 611 792 re f",
    ],
)
def test_pdf_named_colour_full_page_fill_is_decorative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_stream: bytes
) -> None:
    source = tmp_path / "named-colour.pdf"
    source.write_bytes(_three_page_pdf_with_middle_content(
        content_stream, middle_resources=_NAMED_COLOUR_RESOURCES, middle_page_extra=_PRODUCER_PAGE_KEYS,
    ))
    monkeypatch.setattr(extraction, "require_ocr_capabilities", lambda: (_ for _ in ()).throw(AssertionError("OCR")))

    documents = extraction.load_pdf_documents(str(source))

    assert [(document.page_content, document.metadata["page"]) for document in documents] == [
        ("first anchor", 0), ("", 1), ("last anchor", 2)
    ]


@pytest.mark.parametrize("policy", ["skip", "reject"])
def test_pdf_image_page_next_to_a_fill_is_still_ocr_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    """A scanned page (an image XObject) goes to OCR.  An empty OCR result is a
    picture page: ``skip`` (default, 2026-11-16) leaves it out and reads the
    rest; ``reject`` refuses the file."""

    source = tmp_path / "scan-after-fill.pdf"
    source.write_bytes(_three_page_pdf_with_middle_content(
        b"/DeviceRGB cs 1 0.834 0 scn 0 0 612 792 re f q 612 0 0 792 0 0 cm /Im0 Do Q",
        middle_resources=b"<< /XObject << /Im0 10 0 R >> >>",
        middle_page_extra=_PRODUCER_PAGE_KEYS,
        # A real 1x1 greyscale image XObject: the page is a scan.
        extra_objects=(b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
                       b" /BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream",),
    ))
    monkeypatch.setattr(
        extraction,
        "require_ocr_capabilities",
        lambda: OcrCapabilities(renderer="renderer", tesseract="tesseract", languages=("eng",)),
    )
    ocr_pages: list[str] = []

    def empty_ocr(command: list[str], **_kwargs) -> CompletedProcess[str]:
        if command[0] == "renderer":
            ocr_pages.append(command[2])
            Path(command[-1]).with_suffix(".png").write_bytes(b"fixture-image")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(extraction, "_run_checked", empty_ocr)
    monkeypatch.setattr(extraction, "PDF_PICTURE_PAGES", policy)
    if policy == "reject":
        with pytest.raises(DocumentExtractionRejected, match="did not extract text") as error:
            extraction.load_pdf_documents(str(source))
        assert error.value.code == "extraction_invalid_document"
    else:
        documents = extraction.load_pdf_documents(str(source))
        assert [document.metadata["page"] for document in documents] == [0, 2]
    assert ocr_pages == ["2"]


def test_pdf_decorative_full_page_fill_skips_ocr_and_preserves_page_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "decorative.pdf"
    source.write_bytes(_three_page_pdf_with_middle_content(b"0.9 0.8 0.1 rg\n0 0 612 792 re\nf"))
    monkeypatch.setattr(extraction, "require_ocr_capabilities", lambda: (_ for _ in ()).throw(AssertionError("OCR")))

    documents = extraction.load_pdf_documents(str(source))

    assert [(document.page_content, document.metadata["page"]) for document in documents] == [
        ("first anchor", 0), ("", 1), ("last anchor", 2)
    ]


def test_pdf_decorative_boolean_guard_does_not_coerce_text() -> None:
    from pypdf.generic import BooleanObject

    assert extraction._pdf_boolean(BooleanObject(False), expected=False)
    assert extraction._pdf_boolean(False, expected=False)
    assert not extraction._pdf_boolean("False", expected=False)


@pytest.mark.parametrize(
    ("content_stream", "resources", "page_extra"),
    [
        # A band or box (well under a full page) is not a decorative verso.
        (b"0.9 0.8 0.1 rg\n0 0 306 792 re\nf", b"<< >>", b""),
        (b"0.9 0.8 0.1 rg\n0 0 612 792 re\nf\n0 g\n72 72 100 100 re\nf", b"<< >>", b""),
        # Text operators remain OCR-required next to a named-colour fill too.
        (b"/CS0 cs 1 0.834 0 scn 0 0 612 792 re f BT ET", _NAMED_COLOUR_RESOURCES, b""),
        # A pattern colour space can paint anything, so it is never a plain fill.
        (b"/P0 cs /Pat scn 0 0 612 792 re f", b"<< /ColorSpace << /P0 [/Pattern] >> >>", b""),
        # A colour space the page does not define is ambiguous.
        (b"/CS9 cs 1 0 0 scn 0 0 612 792 re f", _NAMED_COLOUR_RESOURCES, b""),
        # An inline image (BI/ID/EI) after a fill keeps the page a possible scan.
        (b"0 g 0 0 612 792 re f q 612 0 0 792 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q", b"<< >>", b""),
        # A form XObject may hold text or images.
        (b"0 g 0 0 612 792 re f /Fm0 Do", b"<< /XObject << /Fm0 10 0 R >> >>", b""),
        # A stroke or a clip is outside the fill-only grammar.
        (b"0 G 0 0 612 792 re S", b"<< >>", b""),
        # Text operators remain OCR-required even if pypdf cannot extract it.
        (b"BT ET", b"<< >>", b""),
        # An XObject resource makes a textless page potentially scanned.
        (b"0.9 0.8 0.1 rg\n0 0 612 792 re\nf", b"<< /XObject << >> >>", b""),
        # Transform operators are intentionally outside the narrow exception.
        (b"q 1 0 0 1 0 0 cm 0.9 0.8 0.1 rg 0 0 612 792 re f Q", b"<< >>", b""),
        # An annotation creates a second visible page surface even if the
        # base stream is just a uniform fill.
        (b"0.9 0.8 0.1 rg\n0 0 612 792 re\nf", b"<< >>", b"/Annots [<< /Subtype /Text /Rect [0 0 1 1] >>]"),
    ],
)
def test_pdf_textless_non_decorative_pages_remain_ocr_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_stream: bytes, resources: bytes, page_extra: bytes
) -> None:
    source = tmp_path / "non-decorative.pdf"
    source.write_bytes(_three_page_pdf_with_middle_content(
        content_stream, middle_resources=resources, middle_page_extra=page_extra
    ))
    monkeypatch.setattr(extraction, "require_ocr_capabilities", lambda: (_ for _ in ()).throw(DocumentExtractionUnavailable("OCR required")))

    with pytest.raises(DocumentExtractionUnavailable, match="OCR required"):
        extraction.load_pdf_documents(str(source))


def test_detect_and_load_text_and_directory_without_external_fetch(tmp_path: Path) -> None:
    visible = tmp_path / "visible.txt"
    visible.write_text("Visible study note", encoding="utf-8")
    hidden = tmp_path / ".hidden.txt"
    hidden.write_text("must not be loaded", encoding="utf-8")
    router = DocumentLoaderRouter()

    assert router.detect(source=str(visible), content_type="text/plain") is InputKind.TEXT
    assert [document.page_content for document in router.load(kind=InputKind.TEXT, source=str(visible))] == [
        "Visible study note"
    ]
    assert router.detect(source=str(tmp_path)) is InputKind.DIRECTORY
    documents = router.load(kind=InputKind.DIRECTORY, source=str(tmp_path))
    assert [document.page_content for document in documents] == ["Visible study note"]


def test_detect_rejects_unknown_requested_kind_and_private_web_targets() -> None:
    router = DocumentLoaderRouter()

    with pytest.raises(ValueError, match="Unsupported input kind"):
        router.detect(source="notes.txt", requested_kind="made-up")
    # ``validate_public_http_url`` (no caller) was removed on 2026-10-11; the
    # private-target refusals are the safe_web policy, pinned in test_safe_web.py.


def test_text_web_and_docx_loaders_stop_at_the_extraction_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loader_router, "MAX_EXTRACTED_CHARACTERS", 8)
    text = tmp_path / "too-long.txt"
    text.write_text("nine chars", encoding="utf-8")
    word = tmp_path / "too-long.docx"
    document = WordDocument()
    document.add_paragraph("nine chars")
    document.save(word)
    router = DocumentLoaderRouter()

    with pytest.raises(ValueError, match="MAX_EXTRACTED_CHARACTERS"):
        router.load(kind=InputKind.TEXT, source=str(text))
    with pytest.raises(ValueError, match="MAX_EXTRACTED_CHARACTERS"):
        router.load(kind=InputKind.UNSTRUCTURED, source=str(word))

    monkeypatch.setattr(
        loader_router,
        "load_public_webpage",
        lambda _url, **_kwargs: [Document(page_content="nine chars", metadata={"source": "fixture"})],
    )
    with pytest.raises(ValueError, match="MAX_EXTRACTED_CHARACTERS"):
        router.load(kind=InputKind.WEB, source="https://example.test/notes")


def test_pptx_loader_extracts_text_frames_and_table_cells_per_slide(tmp_path: Path) -> None:
    source = tmp_path / "lesson.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text_frame.text = "Slide title"
    table = slide.shapes.add_table(1, 2, Inches(1), Inches(2), Inches(5), Inches(1)).table
    table.cell(0, 0).text = "First cell"
    table.cell(0, 1).text = "Second cell"
    presentation.save(source)

    router = DocumentLoaderRouter()
    assert router.detect(source=str(source)) is InputKind.PPTX
    documents = router.load(kind=InputKind.PPTX, source=str(source))

    assert len(documents) == 1
    assert documents[0].metadata["slide"] == 0
    assert documents[0].metadata["page"] == 0
    assert documents[0].page_content == "Slide title\nFirst cell\tSecond cell"


def test_pptx_loader_rejects_unsafe_archive_before_python_pptx_parses_it(tmp_path: Path) -> None:
    source = tmp_path / "unsafe.pptx"
    with ZipFile(source, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "types")
        archive.writestr("ppt/presentation.xml", "presentation")
        archive.writestr("ppt/slides/slide1.xml", "x" * 10_000)

    with pytest.raises(DocumentExtractionRejected, match="PPTX"):
        DocumentLoaderRouter().load(kind=InputKind.PPTX, source=str(source))


def test_docx_loader_rejects_unsafe_archive_before_docx_loader_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "unsafe.docx"
    with ZipFile(source, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "types")
        archive.writestr("word/document.xml", "document")
        archive.writestr("word/media/compressed.bin", "x" * 10_000)

    from langchain_community import document_loaders

    class MustNotParse:
        def __init__(self, _source: str) -> None:
            raise AssertionError("unsafe DOCX reached Docx2txtLoader")

    monkeypatch.setattr(document_loaders, "Docx2txtLoader", MustNotParse)
    with pytest.raises(DocumentExtractionRejected, match="DOCX archive compression ratio") as error:
        DocumentLoaderRouter().load(kind=InputKind.UNSTRUCTURED, source=str(source))
    assert error.value.code == "extraction_resource_limit"


def test_pptx_loader_checks_source_size_before_opening_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "too-large.pptx"
    source.write_bytes(b"x" * 32)
    monkeypatch.setattr(extraction, "MAX_DOCUMENT_SOURCE_BYTES", 16)

    with pytest.raises(DocumentExtractionRejected, match="MAX_DOCUMENT_SOURCE_BYTES"):
        DocumentLoaderRouter().load(kind=InputKind.PPTX, source=str(source))


def test_pptx_loader_reads_a_slide_picture_with_ocr_instead_of_refusing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "figure.png"
    Image.new("RGB", (400, 300), color="white").save(image)
    source = tmp_path / "with-figure.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text_frame.text = "Visible title"
    slide.shapes.add_picture(str(image), Inches(1), Inches(2), Inches(1), Inches(1))
    presentation.save(source)
    monkeypatch.setattr(extraction, "require_tesseract", lambda: ("tesseract", ("eng",)))
    monkeypatch.setattr(
        extraction, "_run_checked", lambda command, **_kwargs: CompletedProcess(command, 0, _tsv("Cornea Lens Retina"), ""),
    )

    (document,) = DocumentLoaderRouter().load(kind=InputKind.PPTX, source=str(source))
    assert document.page_content == "Visible title\n[Image text]\nCornea Lens Retina"
    assert (document.metadata["images"], document.metadata["images_with_text"]) == (1, 1)
    assert document.metadata["extraction_policy"] == extraction.PRESENTATION_EXTRACTION_POLICY


def test_scanned_pdf_requires_explicit_local_ocr_capability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extraction.shutil, "which", lambda _command: None)
    source = tmp_path / "scan.pdf"
    source.write_bytes(_blank_pdf())

    with pytest.raises(DocumentExtractionUnavailable, match="Scanned PDF OCR requires"):
        DocumentLoaderRouter().load(kind=InputKind.PDF, source=str(source))


def test_scanned_pdf_ocr_keeps_page_provenance_and_rejects_empty_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "scan.pdf"
    source.write_bytes(_blank_pdf())
    monkeypatch.setattr(
        extraction,
        "require_ocr_capabilities",
        lambda: OcrCapabilities(renderer="renderer", tesseract="tesseract", languages=("eng",)),
    )

    def successful_run(command: list[str], **_kwargs) -> CompletedProcess[str]:
        if command[0] == "renderer":
            Path(command[-1]).with_suffix(".png").write_bytes(b"fixture-image")
            return CompletedProcess(command, 0, "", "")
        return CompletedProcess(command, 0, _tsv("OCR page text"), "")

    monkeypatch.setattr(extraction, "_run_checked", successful_run)
    documents = DocumentLoaderRouter().load(kind=InputKind.PDF, source=str(source))
    assert [(document.page_content, document.metadata["page"]) for document in documents] == [
        ("OCR page text", 0)
    ]

    def empty_ocr(command: list[str], **_kwargs) -> CompletedProcess[str]:
        if command[0] == "renderer":
            Path(command[-1]).with_suffix(".png").write_bytes(b"fixture-image")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(extraction, "_run_checked", empty_ocr)
    with pytest.raises(DocumentExtractionRejected, match="did not contain indexable text") as error:
        DocumentLoaderRouter().load(kind=InputKind.PDF, source=str(source))
    assert error.value.code == "extraction_invalid_document"


def test_ocr_document_deadline_is_shared_across_all_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extraction, "OCR_DOCUMENT_TIMEOUT_SECONDS", 3)
    moments = iter((102.9, 103.1))
    monkeypatch.setattr(extraction, "monotonic", lambda: next(moments))

    assert extraction._ocr_command_timeout(started_at=100.0) == 1
    with pytest.raises(DocumentExtractionRejected, match="document timeout"):
        extraction._ocr_command_timeout(started_at=100.0)


def test_pdf_text_extraction_stops_before_reading_later_pages_after_character_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction bound applies while walking pages, not after a full decode."""

    source = tmp_path / "bounded.pdf"
    source.write_bytes(b"not parsed by the injected reader")
    seen: list[int] = []

    class Page:
        def __init__(self, index: int) -> None:
            self.index = index

        def extract_text(self) -> str:
            seen.append(self.index)
            if self.index == 0:
                return "x" * 9
            raise AssertionError("later PDF page must not be decoded after the extraction limit")

    class Pages:
        def __len__(self) -> int:
            return 2

        def __getitem__(self, index: int) -> Page:
            return Page(index)

    class Reader:
        pages = Pages()

        def __init__(self, _source: str) -> None:
            pass

    monkeypatch.setitem(__import__("sys").modules, "pypdf", SimpleNamespace(PdfReader=Reader))
    monkeypatch.setattr(extraction, "MAX_EXTRACTED_CHARACTERS", 8)

    with pytest.raises(DocumentExtractionRejected, match="MAX_EXTRACTED_CHARACTERS"):
        extraction.load_pdf_documents(str(source))
    assert seen == [0]


@pytest.mark.parametrize("suffix", ["txt", "docx", "pptx"])
def test_real_bilingual_formats_preserve_negation_numbers_and_order(tmp_path: Path, suffix: str) -> None:
    lines = ["Dose is 12.5 mg, not 125 mg.", "لا توجد حمى. الجرعة ١٢٫٥ ملغ وليست ١٢٥ ملغ."]
    source = tmp_path / f"bilingual.{suffix}"
    if suffix == "txt":
        source.write_text("\n".join(lines), encoding="utf-8")
    elif suffix == "docx":
        document = WordDocument()
        for line in lines:
            document.add_paragraph(line)
        document.save(source)
    else:
        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(2)).text = "\n".join(lines)
        document.save(source)
    router = DocumentLoaderRouter()
    result = "\n".join(d.page_content for d in router.load(kind=router.detect(source=str(source)), source=str(source)))
    assert all(line in result for line in lines)
    assert result.index(lines[0]) < result.index(lines[1])


def test_real_pptx_table_retains_empty_cells_and_row_associations(tmp_path: Path) -> None:
    source = tmp_path / "table.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(3, 3, Inches(1), Inches(1), Inches(8), Inches(3)).table
    rows = [("Treatment", "Dose", "Not indicated"), ("A", "", "لا"), ("B", "12.5 mg, not 125 mg", "")]
    for target, values in zip(table.rows, rows):
        for cell, value in zip(target.cells, values):
            cell.text = value
    presentation.save(source)
    documents = DocumentLoaderRouter().load(kind=InputKind.PPTX, source=str(source))
    assert documents[0].page_content.splitlines() == ["\t".join(row) for row in rows]
    assert documents[0].metadata["page"] == 0

    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker
    chunker = SemanticDocumentChunker(
        embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()),
        embedding_revision="test-only", tokenizer_revision="test-only",
        policy=SemanticChunkPolicy(min_tokens=1, max_tokens=100),
    )
    chunks = chunker.split(documents)
    assert "".join(chunk.page_content for chunk in chunks) == documents[0].page_content
    assert all(chunk.metadata["pages"] == [0] for chunk in chunks)


def test_docx_table_keeps_block_order_empty_cells_and_semantic_text(tmp_path: Path) -> None:
    source = tmp_path / 'table.docx'
    word = WordDocument()
    word.add_paragraph('Before table')
    rows = [('Treatment', 'Dose', 'Note'), ('A', '', 'لا توجد حمى'), ('B', '12.5 mg, not 125 mg', '')]
    table = word.add_table(rows=3, cols=3)
    for row, values in zip(table.rows, rows):
        for cell, value in zip(row.cells, values):
            cell.text = value
    word.add_paragraph('After table')
    word.save(source)
    documents = DocumentLoaderRouter().load(kind=InputKind.UNSTRUCTURED, source=str(source))
    text = documents[0].page_content
    assert text.splitlines() == ['Before table', *['\t'.join(row) for row in rows], 'After table']
    assert documents[0].metadata.get('page') is None
    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker
    chunker = SemanticDocumentChunker(embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()), embedding_revision='test-only', tokenizer_revision='test-only',
        policy=SemanticChunkPolicy(min_tokens=1, max_tokens=100))
    assert ''.join(c.page_content for c in chunker.split(documents)) == text


@pytest.mark.parametrize('complexity', ['merged', 'nested'])
def test_docx_complex_tables_fail_explicitly_instead_of_flattening(tmp_path: Path, complexity: str) -> None:
    source = tmp_path / 'complex.docx'
    word = WordDocument()
    table = word.add_table(rows=2, cols=2)
    table.cell(0, 0).text = 'Do not misassociate this value'
    if complexity == 'merged':
        table.cell(0, 0).merge(table.cell(0, 1))
    else:
        table.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = 'Nested value'
    word.save(source)
    with pytest.raises(DocumentExtractionRejected) as error:
        DocumentLoaderRouter().load(kind=InputKind.UNSTRUCTURED, source=str(source))
    assert error.value.code == 'extraction_unsupported_content'


def test_docx_preserves_headers_hyperlinks_and_footer_without_page_claim(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    word = WordDocument()
    word.sections[0].header.paragraphs[0].text = 'Header'
    para = word.add_paragraph('See ')
    link = OxmlElement('w:hyperlink'); run = OxmlElement('w:r'); text = OxmlElement('w:t')
    text.text = 'reference'; run.append(text); link.append(run); para._p.append(link)
    word.sections[0].footer.paragraphs[0].text = 'Footer'
    path = tmp_path / 'parts.docx'; word.save(path)
    doc = extraction.load_docx_documents(str(path))[0]
    assert doc.page_content == 'Header\nSee reference\nFooter'
    assert 'page' not in doc.metadata


def test_docx_rejects_dtd_and_embedded_image(tmp_path: Path) -> None:
    path = tmp_path / 'entity.docx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', 'fixture')
        archive.writestr('word/document.xml', '<!DOCTYPE document [<!ENTITY x SYSTEM "file:///etc/passwd">]><document/>')
    with pytest.raises(DocumentExtractionRejected, match='declarations'):
        extraction.load_docx_documents(str(path))
    image = tmp_path / 'image.png'; Image.new('RGB', (2, 2)).save(image)
    word = WordDocument(); word.add_paragraph('Caption'); word.add_picture(str(image)); word.save(path)
    with pytest.raises(DocumentExtractionRejected, match='embedded'):
        extraction.load_docx_documents(str(path))


@pytest.mark.parametrize("node_tag", ["w:sym", "m:oMath", "w:moveFrom", "w:moveTo", "w:vanish"])
def test_docx_unsupported_inline_content_does_not_silently_disappear(tmp_path: Path, node_tag: str) -> None:
    from docx.oxml import OxmlElement
    document = WordDocument()
    paragraph = document.add_paragraph("Dose is ")
    paragraph._p.append(OxmlElement(node_tag))
    paragraph.add_run("125 mg")
    source = tmp_path / "unsupported-inline.docx"
    document.save(source)
    with pytest.raises(DocumentExtractionRejected) as caught:
        extraction.load_docx_documents(str(source))
    assert caught.value.code == "extraction_unsupported_content"


def test_docx_nonbreaking_and_soft_hyphens_are_preserved(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    document = WordDocument()
    paragraph = document.add_paragraph()
    run = paragraph.add_run("non")
    run._r.append(OxmlElement("w:noBreakHyphen"))
    paragraph.add_run("toxic; re")
    paragraph.runs[-1]._r.append(OxmlElement("w:softHyphen"))
    paragraph.add_run("evaluate")
    source = tmp_path / "hyphens.docx"
    document.save(source)
    assert extraction.load_docx_documents(str(source))[0].page_content == "non‑toxic; re­evaluate"



def test_docx_wrapped_table_cell_content_is_rejected_instead_of_dropped(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    document = WordDocument()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.text = "not 125 mg"
    paragraph = cell.paragraphs[0]._p
    wrapper = OxmlElement("w:customXml")
    cell._tc.remove(paragraph)
    wrapper.append(paragraph)
    cell._tc.append(wrapper)
    document.add_paragraph("Other content must not make this a partial success.")
    source = tmp_path / "wrapped-cell.docx"
    document.save(source)
    with pytest.raises(DocumentExtractionRejected) as caught:
        extraction.load_docx_documents(str(source))
    assert caught.value.code == "extraction_unsupported_content"


def _numbered_word():
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    word = WordDocument()
    numbering = word.part.numbering_part.element
    abstract = OxmlElement('w:abstractNum'); abstract.set(qn('w:abstractNumId'), '90')
    for level, start, pattern in [(0, 5, '%1.'), (1, 1, '%1.%2.')]:
        lvl = OxmlElement('w:lvl'); lvl.set(qn('w:ilvl'), str(level))
        for tag, value in [('start', str(start)), ('numFmt', 'decimal'), ('lvlText', pattern)]:
            child = OxmlElement('w:' + tag); child.set(qn('w:val'), value); lvl.append(child)
        abstract.append(lvl)
    numbering.append(abstract)
    for number, start in [(90, None), (91, 20)]:
        num = OxmlElement('w:num'); num.set(qn('w:numId'), str(number))
        ref = OxmlElement('w:abstractNumId'); ref.set(qn('w:val'), '90'); num.append(ref)
        if start is not None:
            override = OxmlElement('w:lvlOverride'); override.set(qn('w:ilvl'), '0')
            value = OxmlElement('w:startOverride'); value.set(qn('w:val'), str(start)); override.append(value); num.append(override)
        numbering.append(num)
    def add(text, number=90, level=0):
        p = word.add_paragraph(text); props = p._p.get_or_add_pPr(); propsnum = OxmlElement('w:numPr')
        for tag, value in [('ilvl', level), ('numId', number)]:
            child=OxmlElement('w:'+tag); child.set(qn('w:val'),str(value)); propsnum.append(child)
        props.append(propsnum)
    return word, add, abstract


def test_docx_numbering_nested_default_restart_and_start_override(tmp_path: Path) -> None:
    word, add, _ = _numbered_word()
    add('First clinical step'); add('Nested action', level=1); add('Next action', level=1)
    add('Second clinical step'); add('Nested restarts', level=1); add('Explicit restart', number=91)
    word.add_paragraph('Ordinary paragraph')
    path=tmp_path/'steps.docx'; word.save(path)
    assert extraction.load_docx_documents(str(path))[0].page_content.splitlines() == [
        '5. First clinical step','5.1. Nested action','5.2. Next action',
        '6. Second clinical step','6.1. Nested restarts','20. Explicit restart','Ordinary paragraph']


def test_docx_unhandled_number_format_fails_instead_of_losing_labels(tmp_path: Path) -> None:
    from docx.oxml.ns import qn
    word, add, abstract = _numbered_word()
    abstract[0].find(qn('w:numFmt')).set(qn('w:val'), 'upperRoman')
    add('Critical instruction');path=tmp_path/'roman.docx';word.save(path)
    with pytest.raises(DocumentExtractionRejected):extraction.load_docx_documents(str(path))


def test_docx_style_numbering_and_unicode_bullet(tmp_path: Path) -> None:
    from docx.oxml.ns import qn
    word = WordDocument();word.add_paragraph('Step one', style='List Number');word.add_paragraph('Step two', style='List Number')
    path=tmp_path/'styled.docx';word.save(path)
    assert extraction.load_docx_documents(str(path))[0].page_content == '1. Step one\n2. Step two'
    word, add, abstract = _numbered_word()
    abstract[0].find(qn('w:numFmt')).set(qn('w:val'), 'bullet')
    abstract[0].find(qn('w:lvlText')).set(qn('w:val'), '•')
    add('Do not increase dose');path=tmp_path/'bullet.docx';word.save(path)
    assert extraction.load_docx_documents(str(path))[0].page_content == '• Do not increase dose'


def test_docx_explicit_level_restart_is_not_silently_assumed(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    word, add, abstract = _numbered_word()
    restart=OxmlElement('w:lvlRestart');restart.set(qn('w:val'),'0');abstract[1].append(restart)
    add('Step');add('Does not restart',level=1);path=tmp_path/'restart.docx';word.save(path)
    with pytest.raises(DocumentExtractionRejected):extraction.load_docx_documents(str(path))


def test_docx_explicit_zero_numbering_cancels_inherited_list(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    word=WordDocument();p=word.add_paragraph('Unnumbered instruction',style='List Number')
    props=OxmlElement('w:numPr');number=OxmlElement('w:numId');number.set(qn('w:val'),'0');props.append(number);p._p.get_or_add_pPr().append(props)
    path=tmp_path/'cancel.docx';word.save(path)
    assert extraction.load_docx_documents(str(path))[0].page_content == 'Unnumbered instruction'


@pytest.mark.parametrize('case', ['none', 'private_glyph', 'font_mapping'])
def test_docx_ambiguous_bullet_or_no_number_format_is_explicitly_unsupported(tmp_path: Path, case: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    word, add, abstract = _numbered_word();lvl=abstract[0]
    lvl.find(qn('w:numFmt')).set(qn('w:val'),'none' if case=='none' else 'bullet')
    lvl.find(qn('w:lvlText')).set(qn('w:val'),'\uf0b7' if case=='private_glyph' else '•')
    if case=='font_mapping':
        props=OxmlElement('w:rPr');font=OxmlElement('w:rFonts');font.set(qn('w:ascii'),'Wingdings');props.append(font);lvl.append(props)
    add('Instruction');path=tmp_path/'ambiguous-bullet.docx';word.save(path)
    with pytest.raises(DocumentExtractionRejected):extraction.load_docx_documents(str(path))


# ---------------------------------------------------------------------------
# Re-homed from test/scr/controllers/test_datacontroller.py (D18, 2026-10-06).
#
# Those cases exercised real loader/extraction behaviour, but only through the
# retired legacy ``DataController._load_upload``.  They now drive the same
# loaders through the call the live library worker makes on every ingestion
# (``scr.stores.library.pipeline.extract_staged_file``): the staged original is
# written to a temporary ``source<suffix>`` file with mode 0600 and the default
# ``build_document_ingestion_graph()`` is invoked with ``requested_kind="auto"``.
# ---------------------------------------------------------------------------


def _text_pdf(text: str) -> bytes:
    """Build one small standards-compliant PDF without a network fixture."""

    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(obj)
        content.extend(b"\nendobj\n")
    xref_offset = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(content)


def _worker_extract(tmp_path: Path, *, suffix: str, content: bytes, content_type: str | None) -> dict:
    """Invoke the default ingestion graph exactly as the live library worker does."""

    from scr.stores.documents.ingestion_graph import build_document_ingestion_graph

    source = tmp_path / f"source{suffix}"
    source.write_bytes(content)
    source.chmod(0o600)
    return build_document_ingestion_graph().invoke(
        {"source": str(source), "content_type": content_type, "requested_kind": "auto"}
    )


@pytest.mark.parametrize(
    ("suffix", "content_type", "expected_kind", "expected_text"),
    [
        (".txt", "text/plain", "text", "plain text extraction"),
        (".pdf", "application/pdf", "pypdf", "PDF verified extraction"),
    ],
)
def test_worker_extraction_reads_real_text_from_supported_text_and_pdf(
    tmp_path: Path, suffix: str, content_type: str, expected_kind: str, expected_text: str
) -> None:
    content = expected_text.encode("utf-8") if suffix == ".txt" else _text_pdf(expected_text)

    result = _worker_extract(tmp_path, suffix=suffix, content=content, content_type=content_type)

    assert result["input_kind"] == expected_kind
    assert len(result["normalized_documents"]) == len(result["chunks"]) == 1
    assert expected_text in result["normalized_documents"][0].page_content
    assert expected_text in result["chunks"][0].page_content


def test_worker_extraction_reads_real_docx_text(tmp_path: Path) -> None:
    built = tmp_path / "built.docx"
    document = WordDocument()
    document.add_paragraph("DOCX verified extraction")
    document.save(built)

    result = _worker_extract(
        tmp_path,
        suffix=".docx",
        content=built.read_bytes(),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    assert result["input_kind"] == "unstructured"
    assert len(result["normalized_documents"]) == len(result["chunks"]) == 1
    assert result["normalized_documents"][0].page_content == "DOCX verified extraction"


def test_worker_extraction_reads_real_pptx_text_with_slide_provenance(tmp_path: Path) -> None:
    built = tmp_path / "built.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text_frame.text = "PPTX verified extraction"
    presentation.save(built)

    result = _worker_extract(
        tmp_path,
        suffix=".pptx",
        content=built.read_bytes(),
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )

    assert result["input_kind"] == "pptx"
    assert result["normalized_documents"][0].page_content == "PPTX verified extraction"
    assert result["normalized_documents"][0].metadata["page"] == result["chunks"][0].metadata["page"] == 0


def test_worker_extraction_rejects_corrupt_pdf_with_a_fixed_safe_reason(tmp_path: Path) -> None:
    # The legacy controller refused this in its own pypdf page-count pre-check;
    # on the live path the PDF loader refuses it with the same fixed message.
    with pytest.raises(DocumentExtractionRejected, match="PDF could not be read safely"):
        _worker_extract(
            tmp_path, suffix=".pdf", content=b"%PDF-not-really-a-document", content_type="application/pdf"
        )


@pytest.mark.parametrize(
    ("suffix", "content", "content_type", "error_type", "error_match"),
    [
        (".txt", b" \n\t", "text/plain", ValueError, "did not extract any indexable text"),
        # Capability absence is injected, independent of installed OCR tools.
        (".pdf", _text_pdf(""), "application/pdf", DocumentExtractionUnavailable, "requires local"),
    ],
)
def test_worker_extraction_rejects_valid_but_empty_extraction(
    tmp_path: Path,
    suffix: str,
    content: bytes,
    content_type: str,
    error_type: type[Exception],
    error_match: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extraction.shutil, "which", lambda _command: None)
    with pytest.raises(error_type, match=error_match):
        _worker_extract(tmp_path, suffix=suffix, content=content, content_type=content_type)


def test_worker_extraction_rejects_corrupt_docx_before_the_third_party_parser(tmp_path: Path) -> None:
    # The archive is an Office Open XML candidate by signature only.  The
    # structural check is deterministic: neither a raw zip exception nor a
    # third-party parser detail reaches the caller.  (The worker also runs its
    # own byte-level ``pipeline.validate_docx_archive`` before the graph; that
    # check is library code and is pinned in the library pipeline tests.)
    with pytest.raises(DocumentExtractionRejected, match="DOCX archive is invalid"):
        _worker_extract(tmp_path, suffix=".docx", content=b"PK\x03\x04not-a-zip", content_type=None)


def test_worker_extraction_blank_pdf_with_available_ocr_rejects_empty_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        extraction,
        "require_ocr_capabilities",
        lambda: OcrCapabilities(renderer="renderer", tesseract="tesseract", languages=("eng",)),
    )

    def empty_ocr(command, **kwargs):
        if command[0] == "renderer":
            Path(command[-1]).with_suffix(".png").write_bytes(b"fixture-image")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(extraction, "_run_checked", empty_ocr)
    with pytest.raises(DocumentExtractionRejected) as error:
        _worker_extract(tmp_path, suffix=".pdf", content=_text_pdf(""), content_type="application/pdf")
    assert error.value.code == "extraction_invalid_document"


def test_text_pdf_with_proven_empty_middle_page_keeps_page_numbers_without_ocr(tmp_path, monkeypatch):
    source = tmp_path / 'empty-verso.pdf'
    source.write_bytes(_three_page_pdf_with_middle_content(b''))
    def unexpected_ocr():
        raise AssertionError('Structurally blank page must not require OCR')
    monkeypatch.setattr(extraction, 'require_ocr_capabilities', unexpected_ocr)
    documents = extraction.load_pdf_documents(str(source))
    assert len(documents) == 3
    assert documents[1].page_content == ''
    assert documents[2].metadata['page'] == 2
    assert 'anchor' in documents[0].page_content


def _tsv(text: str) -> str:
    """tesseract ``tsv`` output with every word at confidence 95 (the shape ``confident_text`` reads)."""

    rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for line_number, line in enumerate(text.splitlines(), start=1):
        for word_number, word in enumerate(line.split(), start=1):
            rows.append(f"5\t1\t1\t1\t{line_number}\t{word_number}\t0\t0\t1\t1\t95\t{word}")
    return "\n".join(rows) + "\n"



@pytest.mark.parametrize("name", ["fpdf-ascii.pdf", "fpdf-arabic.pdf", "quartz-arabic.pdf"])
def test_isolated_pdf_matches_existing_fixture(name):
    settings = loader_router.PdfIsolationSettings(enabled=True, timeout_seconds=30)
    isolated = DocumentLoaderRouter(pdf_isolation=settings)
    source = Path(__file__).parents[3] / "fixtures" / "arabic_pdf_quality" / name
    try:
        expected = DocumentLoaderRouter().load(kind=InputKind.PDF, source=str(source))
    except DocumentExtractionRejected as error:
        with pytest.raises(DocumentExtractionRejected) as caught:
            isolated.load(kind=InputKind.PDF, source=str(source))
        assert caught.value.code == error.code
    else:
        assert isolated.load(kind=InputKind.PDF, source=str(source)) == expected


def test_isolated_pdf_timeout_terminates_child():
    settings = loader_router.PdfIsolationSettings(enabled=True, timeout_seconds=0.001)
    source = Path(__file__).parents[3] / "fixtures" / "arabic_pdf_quality" / "fpdf-ascii.pdf"
    with pytest.raises(DocumentExtractionRejected) as caught:
        DocumentLoaderRouter(pdf_isolation=settings).load(kind=InputKind.PDF, source=str(source))
    assert caught.value.code == "extraction_timeout"


def test_pdf_subprocess_obeys_shorter_caller_deadline():
    settings = loader_router.PdfIsolationSettings(enabled=True, timeout_seconds=30)
    source = Path(__file__).parents[3] / "fixtures" / "arabic_pdf_quality" / "fpdf-ascii.pdf"
    with pytest.raises(DocumentExtractionRejected) as caught:
        DocumentLoaderRouter(pdf_isolation=settings).load(kind=InputKind.PDF, source=str(source), timeout_seconds=0.001)
    assert caught.value.code == "extraction_timeout"
