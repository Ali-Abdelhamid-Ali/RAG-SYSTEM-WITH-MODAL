"""Build the local assets of the Harness² corpus v2 under ``.cache/harness/`` (never git).

    .venv/bin/python tools/dev/harness_eval/build_assets.py

Every asset is made from material we may redistribute:

* the NEI fact sheets in ``test/evaluation/sources/`` (NEI public-domain informational text,
  ``test/evaluation/ophthalmology_sources_manifest.v2.json``), turned into the four student-file
  formats (PDF, DOCX, PPTX, TXT) and one scanned (image-only) PDF;
* two short Arabic study notes written for this corpus (no student wrote them);
* the NEI sagittal eye diagram (U.S. federal public domain) as two DICOM files
  (``MONOCHROME2`` and an inverted ``MONOCHROME1``), uncompressed, one 2D slice.

The owner's chest X-ray is masked separately (name, ID and date covered) and is not built here.
``assets.json`` records each file's source, licence and sha256.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCES = ROOT / "test/evaluation/sources"
OUT = ROOT / ".cache/harness"
FILES = OUT / "files"
IMAGES = OUT / "images"
NEI_LICENCE = "NEI public-domain informational text (test/evaluation/ophthalmology_sources_manifest.v2.json)"
AUTHORED = "written for this corpus (Harness² v2, 2026-11-10); no student text"

# Two short Arabic notes. Their sentences are the gold of the Arabic file questions.
AR_GLAUCOMA = (
    "ملخص محاضرة الجلوكوما (الماء الأزرق)\n\n"
    "الجلوكوما مجموعة من الأمراض التي تتلف العصب البصري، وهو الجزء الذي ينقل إشارات الرؤية من العين إلى الدماغ.\n"
    "أشهر أنواعها الجلوكوما مفتوحة الزاوية، وفيها يتجمع السائل داخل العين ببطء فيرتفع الضغط.\n"
    "لا تسبب الجلوكوما في بدايتها أي ألم أو أعراض، ولذلك يفقد المريض الرؤية الجانبية أولًا دون أن يلاحظ.\n"
    "يُكتشف المرض بفحص شامل للعين بعد توسيع الحدقة، ولا يكفي قياس ضغط العين وحده.\n"
    "العلاج بالقطرات أو بالليزر أو بالجراحة يبطئ تلف العصب، لكنه لا يعيد الرؤية التي فُقدت.\n"
)
AR_CATARACT = (
    "مذكرة: الساد (المياه البيضاء)\n\n"
    "الساد هو عتامة في عدسة العين تجعل الرؤية ضبابية.\n"
    "أكثر أسبابه شيوعًا التقدم في العمر، ومن عوامل خطره السكري والتدخين والتعرض الطويل لأشعة الشمس.\n"
    "من أعراضه الوهج حول الأضواء وبهتان الألوان وصعوبة الرؤية ليلًا.\n"
    "العلاج الوحيد الفعال هو الجراحة، وفيها تُزال العدسة المعتمة وتوضع عدسة صناعية شفافة مكانها.\n"
)


def pdf_text(path: Path) -> str:
    return subprocess.run(["pdftotext", str(path), "-"], check=True, capture_output=True, text=True).stdout


def paragraphs(text: str) -> list[str]:
    return [" ".join(block.split()) for block in text.split("\n\n") if block.strip()]


def write_docx(path: Path, blocks: list[str]) -> None:
    from docx import Document

    document = Document()
    for block in blocks:
        document.add_paragraph(block)
    document.save(str(path))


def write_pptx(path: Path, blocks: list[str], *, per_slide: int = 3) -> None:
    from pptx import Presentation

    deck = Presentation()
    layout = deck.slide_layouts[1]
    for start in range(0, len(blocks), per_slide):
        slide = deck.slides.add_slide(layout)
        slide.shapes.title.text = blocks[start][:60]
        slide.placeholders[1].text = "\n".join(blocks[start:start + per_slide])
    deck.save(str(path))


def write_scanned_pdf(source: Path, path: Path) -> None:
    """Every page rendered to a 150-dpi image and saved as an image-only PDF (no text layer)."""
    from PIL import Image

    with tempfile.TemporaryDirectory() as work:
        subprocess.run(["pdftoppm", "-r", "150", "-gray", "-png", str(source), f"{work}/page"], check=True)
        pages = [Image.open(p).convert("RGB") for p in sorted(Path(work).glob("page*.png"))]
        pages[0].save(str(path), save_all=True, append_images=pages[1:], resolution=150)


def write_dicom(source: Path, path: Path, *, inverted: bool) -> None:
    import numpy as np
    import pydicom
    from PIL import Image
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

    pixels = np.asarray(Image.open(source).convert("L"), dtype=np.uint8)
    if inverted:
        pixels = 255 - pixels  # MONOCHROME1: the reader must invert it back
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.Modality = "OT"
    ds.PatientName = "Anonymous"
    ds.PatientID = "0"
    ds.Rows, ds.Columns = pixels.shape
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME1" if inverted else "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0
    ds.PixelData = pixels.tobytes()
    try:
        ds.save_as(str(path), enforce_file_format=True)  # pydicom >= 3
    except TypeError:
        ds.save_as(str(path), write_like_original=False)  # pydicom 2
    pydicom.dcmread(str(path)).pixel_array  # noqa: B018 -- the file must read back


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build() -> dict:
    FILES.mkdir(parents=True, exist_ok=True)
    IMAGES.mkdir(parents=True, exist_ok=True)
    assets: dict[str, dict] = {}

    def record(path: Path, source: str, licence: str, **extra):
        assets[str(path.relative_to(ROOT))] = {"source": source, "licence": licence, "sha256": sha(path), **extra}

    glaucoma = FILES / "en-glaucoma.pdf"
    shutil.copyfile(SOURCES / "nei-facts-about-glaucoma.pdf", glaucoma)
    record(glaucoma, "NEI Facts About Glaucoma", NEI_LICENCE, format="pdf", lang="en", scanned=False)

    myopia = FILES / "en-myopia.docx"
    write_docx(myopia, paragraphs(pdf_text(SOURCES / "nei-nearsightedness.pdf")))
    record(myopia, "NEI Nearsightedness", NEI_LICENCE, format="docx", lang="en", scanned=False)

    hyperopia = FILES / "en-hyperopia.pptx"
    write_pptx(hyperopia, paragraphs(pdf_text(SOURCES / "nei-farsightedness.pdf")))
    record(hyperopia, "NEI Farsightedness", NEI_LICENCE, format="pptx", lang="en", scanned=False)

    glossary = FILES / "en-diabetes-glossary.txt"
    glossary.write_text(pdf_text(SOURCES / "nei-diabetes-glossary.pdf"), encoding="utf-8")
    record(glossary, "NEI diabetes glossary", NEI_LICENCE, format="txt", lang="en", scanned=False)

    scanned = FILES / "en-vision-after-50-scanned.pdf"
    write_scanned_pdf(SOURCES / "nei-vision-after-50.pdf", scanned)
    record(scanned, "NEI Taking Care of Your Vision After 50 (rendered to images)", NEI_LICENCE,
           format="pdf", lang="en", scanned=True)

    ar_txt = FILES / "ar-glaucoma-notes.txt"
    ar_txt.write_text(AR_GLAUCOMA, encoding="utf-8")
    record(ar_txt, "Arabic glaucoma notes", AUTHORED, format="txt", lang="ar", scanned=False)

    ar_docx = FILES / "ar-cataract-notes.docx"
    write_docx(ar_docx, [line for line in AR_CATARACT.splitlines() if line.strip()])
    record(ar_docx, "Arabic cataract notes", AUTHORED, format="docx", lang="ar", scanned=False)

    diagram = SOURCES / "nei_eye_diagram_sagittal_public_domain.jpg"
    for name, inverted in (("nei-eye-diagram-mono2.dcm", False), ("nei-eye-diagram-mono1.dcm", True)):
        path = IMAGES / name
        write_dicom(diagram, path, inverted=inverted)
        record(path, "NEI sagittal eye diagram as DICOM", "U.S. federal public domain",
               photometric="MONOCHROME1" if inverted else "MONOCHROME2")

    masked = IMAGES / "owner-cxr-masked.png"
    if masked.exists():
        record(masked, "the owner's chest X-ray, name/ID/date masked", "owner's own; never in git",
               labels=["pneumonia", "pleural effusion"])
    (OUT / "assets.json").write_text(json.dumps(assets, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return assets


if __name__ == "__main__":
    for key, value in build().items():
        print(key, value["sha256"][:12])
