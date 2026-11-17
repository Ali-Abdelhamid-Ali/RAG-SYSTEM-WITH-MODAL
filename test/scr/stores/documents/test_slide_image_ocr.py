from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from scr.stores.documents.slide_image_ocr import (
    MAX_UPSCALE,
    SlideImageOcrSettings,
    confident_text,
    ocr_languages,
    png_for_ocr,
)

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def tsv(*words: tuple[int, str, float]) -> str:
    """(line, word, confidence) rows in tesseract's ``tsv`` shape."""

    rows = [HEADER] + [f"5\t1\t1\t1\t{line}\t{n}\t0\t0\t1\t1\t{conf}\t{word}" for n, (line, word, conf) in enumerate(words, 1)]
    return "\n".join(rows)


def image(size: tuple[int, int], mode: str = "RGB") -> bytes:
    out = BytesIO()
    Image.new(mode, size, "white" if mode != "RGBA" else (255, 0, 0, 0)).save(out, format="PNG")
    return out.getvalue()


def test_only_confident_words_are_kept_line_by_line() -> None:
    output = tsv((1, "Cell", 96), (1, "wall", 91), (1, "xq#", 20), (2, "1/v", 88), (2, "=", 90), (2, "2/r", 85))
    assert confident_text(output, min_word_confidence=70, min_words=3) == "Cell wall\n1/v = 2/r"


def test_a_picture_with_too_few_confident_words_adds_nothing() -> None:
    output = tsv((1, "Ma,", 75), (1, "=", 99), (2, "noise", 40))
    assert confident_text(output, min_word_confidence=70, min_words=2) == ""


def test_symbols_never_count_as_words() -> None:
    assert confident_text(tsv((1, "=", 99), (1, "+", 99), (1, "Fock", 80)), min_word_confidence=70, min_words=2) == ""


def test_a_small_picture_is_skipped_and_a_huge_one_refused() -> None:
    assert png_for_ocr(image((10, 10)), min_pixels=400, max_pixels=10_000) is None
    assert png_for_ocr(image((200, 200)), min_pixels=1, max_pixels=10_000) is None
    assert png_for_ocr(b"not an image", min_pixels=1, max_pixels=10_000) is None


def test_a_small_label_picture_is_enlarged_in_grayscale() -> None:
    png = png_for_ocr(image((236, 382)), min_pixels=1, max_pixels=20_000_000, upscale_min_side=1000)
    with Image.open(BytesIO(png)) as prepared:
        assert prepared.mode == "L"
        assert prepared.size == (round(236 * 1000 / 382), 1000)
    big = png_for_ocr(image((100, 100)), min_pixels=1, max_pixels=20_000_000, upscale_min_side=1000)
    with Image.open(BytesIO(big)) as prepared:
        assert prepared.size == (100 * MAX_UPSCALE, 100 * MAX_UPSCALE)


def test_a_transparent_picture_is_flattened_on_white() -> None:
    assert png_for_ocr(image((300, 300), "RGBA"), min_pixels=1, max_pixels=20_000_000) is not None


def test_arabic_is_read_only_where_the_document_has_arabic() -> None:
    assert ocr_languages(("eng", "ara"), "Snell's law") == ("eng",)
    assert ocr_languages(("eng", "ara"), "قانون سنل") == ("eng", "ara")
    assert ocr_languages(("eng", "ara"), "") == ("eng", "ara")  # no text at all: keep every language
    assert ocr_languages(("eng",), "anything") == ("eng",)


def test_settings_from_the_environment() -> None:
    default = SlideImageOcrSettings.from_environment({})
    assert default == SlideImageOcrSettings()
    custom = SlideImageOcrSettings.from_environment({
        "RAG_SLIDE_IMAGE_OCR_ENABLED": "false", "RAG_SLIDE_IMAGE_OCR_MIN_WORD_CONFIDENCE": "80",
        "RAG_SLIDE_IMAGE_OCR_RETRY_THRESHOLDING_METHOD": "-1",
    })
    assert (custom.enabled, custom.min_word_confidence, custom.retry_thresholding_method) == (False, 80, -1)
    for name, value in (("ENABLED", "yes"), ("MIN_WORD_CONFIDENCE", "101"), ("MIN_WORDS", "x")):
        with pytest.raises(ValueError):
            SlideImageOcrSettings.from_environment({f"RAG_SLIDE_IMAGE_OCR_{name}": value})
