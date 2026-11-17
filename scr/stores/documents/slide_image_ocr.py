"""OCR of the pictures on presentation slides (PPT and PPTX), with local libraries only.

A slide picture is decoded with Pillow, normalised to PNG and read by the
local ``tesseract`` (``extraction.py`` runs the command under the document's
OCR deadline).  Most lecture pictures are photographs or diagrams with a few
labels, so only words tesseract is confident about are kept, and a picture
contributes text only when enough of them remain: a photograph of bacteria
must add nothing rather than invented letters.

Pure helpers only: no subprocess here, so the policy is testable without a
tesseract binary.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import os
from typing import Mapping

__all__ = ["SlideImageOcrSettings", "png_for_ocr", "confident_text", "ocr_languages"]

_PREFIX = "RAG_SLIDE_IMAGE_OCR_"


def _int(environ: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = environ.get(_PREFIX + name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{_PREFIX}{name} must be an integer") from error
    if not low <= value <= high:
        raise ValueError(f"{_PREFIX}{name} must be {low}..{high}")
    return value


@dataclass(frozen=True, slots=True)
class SlideImageOcrSettings:
    """``RAG_SLIDE_IMAGE_OCR_*``; defaults measured on the 2026-11-16 lecture set."""

    enabled: bool = True
    #: Smaller pictures are icons and bullets; they hold no readable text.
    min_pixels: int = 40_000
    #: tesseract word confidence (0..100) a word needs to be kept.
    min_word_confidence: int = 70
    #: Confident words a picture needs before its text is used at all.
    min_words: int = 3
    #: Pictures read per document; the rest are counted, not read.
    max_images_per_document: int = 200
    #: A picture whose longer side is shorter is enlarged (at most 3x) before
    #: OCR: slide labels are small (measured: a 236x382 label picture read
    #: nothing as is and every label at 2x after grayscale and autocontrast).
    upscale_min_side: int = 1000
    #: Confident words a whole scanned PDF page needs: a picture slide's
    #: title is often one or two words ("CANTHI", measured 2026-11-16).
    page_min_words: int = 1
    #: tesseract ``thresholding_method`` retried when the default (0, Otsu)
    #: keeps no confident word; 2 is Sauvola (local), which reads dark text
    #: on a coloured slide background (measured 2026-11-16: four eyelid
    #: pages read nothing with Otsu and fully with Sauvola).  -1 = no retry.
    retry_thresholding_method: int = 2

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "SlideImageOcrSettings":
        environ = os.environ if environ is None else environ
        enabled = environ.get(_PREFIX + "ENABLED", "true").strip().lower()
        if enabled not in ("true", "false"):
            raise ValueError(f"{_PREFIX}ENABLED must be true or false")
        default = cls()
        return cls(
            enabled=enabled == "true",
            min_pixels=_int(environ, "MIN_PIXELS", default.min_pixels, 1, 50_000_000),
            min_word_confidence=_int(environ, "MIN_WORD_CONFIDENCE", default.min_word_confidence, 0, 100),
            min_words=_int(environ, "MIN_WORDS", default.min_words, 1, 1_000),
            max_images_per_document=_int(environ, "MAX_IMAGES_PER_DOCUMENT", default.max_images_per_document, 0, 10_000),
            upscale_min_side=_int(environ, "UPSCALE_MIN_SIDE", default.upscale_min_side, 0, 4_000),
            page_min_words=_int(environ, "PAGE_MIN_WORDS", default.page_min_words, 1, 1_000),
            retry_thresholding_method=_int(environ, "RETRY_THRESHOLDING_METHOD", default.retry_thresholding_method, -1, 2),
        )


#: The largest enlargement applied to a small picture.
MAX_UPSCALE = 3


def png_for_ocr(data: bytes, *, min_pixels: int, max_pixels: int, upscale_min_side: int = 0) -> bytes | None:
    """The picture as a grayscale, autocontrasted PNG for tesseract.

    ``None`` when it is too small, too large or undecodable.  A picture whose
    longer side is under ``upscale_min_side`` is enlarged (LANCZOS, at most
    ``MAX_UPSCALE`` times, never past ``max_pixels``).
    """

    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as probe:
            width, height = probe.size
        if width * height < min_pixels or width * height > max_pixels:
            return None
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.mode not in ("L", "RGB"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                if image.mode == "RGBA":
                    canvas = Image.new("RGB", image.size, "white")
                    canvas.paste(image, mask=image.getchannel("A"))
                    image = canvas
            image = ImageOps.autocontrast(image.convert("L"))
            longer = max(width, height)
            if upscale_min_side and longer < upscale_min_side:
                factor = min(MAX_UPSCALE, upscale_min_side / longer, (max_pixels / (width * height)) ** 0.5)
                if factor > 1:
                    image = image.resize((round(width * factor), round(height * factor)), Image.LANCZOS)
            out = BytesIO()
            image.save(out, format="PNG")
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None


def confident_text(tsv: str, *, min_word_confidence: int, min_words: int) -> str:
    """Lines of the confident words in tesseract ``tsv`` output; ``""`` when too few."""

    lines: dict[tuple[str, str, str, str], list[str]] = {}
    kept = 0
    rows = tsv.splitlines()
    for row in rows[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or cells[0] != "5":
            continue
        word = cells[11].strip()
        try:
            confidence = float(cells[10])
        except ValueError:
            continue
        if not word or confidence < min_word_confidence:
            continue
        # Confident symbols (=, +, /) stay in their line; only words count.
        lines.setdefault((cells[1], cells[2], cells[3], cells[4]), []).append(word)
        kept += any(ch.isalnum() for ch in word)
    if kept < min_words:
        return ""
    return "\n".join(" ".join(words) for words in lines.values())


def ocr_languages(configured: tuple[str, ...], document_text: str) -> tuple[str, ...]:
    """The configured languages, without Arabic for a document that has no Arabic letters.

    ``eng+ara`` on an English slide turns symbols and equations into Arabic
    letters (measured 2026-11-16 on the optics lectures), so Arabic is read
    only where the document itself is written partly in Arabic.  A document
    with no text at all keeps every configured language.
    """

    has_letters = any(ch.isalpha() for ch in document_text)
    if "ara" in configured and len(configured) > 1 and has_letters and not any("\u0600" <= ch <= "\u06ff" for ch in document_text):
        return tuple(language for language in configured if language != "ara")
    return configured
