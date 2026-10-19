"""Right-to-left PDF text must come out in logical order with every number intact.

pypdf 6.19.0 reverses Arabic-Indic numbers (`١٥` -> `٥١`) on every producer and,
depending on the producer, reverses Arabic letters or drops whole segments.
These tests run the real ``load_pdf_documents`` on synthetic PDFs from two
independent shaping/bidi stacks (CoreText/Quartz and FPDF2+HarfBuzz) and assert
the exact extracted string of every line. Ground truth is the typed logical
string, never another parser's output.

The cross-parser disagreement gate needs Poppler and has its own tests
(``test_extraction.py``, moved there from ``test_pdf_quality_gate.py`` on
2026-10-06); here it is replaced by a recorder so that what
is asserted is exactly the text the gate, the chunker and the index receive.
"""
from __future__ import annotations

import json
import random
import re
import unicodedata
from collections import Counter
from pathlib import Path

import pytest

from scr.stores.documents import extraction as e

ROOT = Path(__file__).resolve().parents[3] / "fixtures"
FIXTURES = ROOT / "arabic_numeric_bidi"
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))
# CoreText writes the mirrored glyph's code point into ToUnicode; see cases.json.
PRODUCER_RESIDUALS = {("quartz-numeric-arabic.pdf", "brackets"): "الجرعة )5 ملغ( يوميا"}
NUMBER = re.compile(r"[0-9٠-٩۰-۹]+(?:[.,:/٫٬][0-9٠-٩۰-۹]+)*")


@pytest.fixture
def gate(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(e, "_check_arabic_pdf_quality", lambda path, texts, *, deadline: seen.append(list(texts)))
    return seen


def _expected(name: str) -> list[tuple[str, str]]:
    return [(line["case"], PRODUCER_RESIDUALS.get((name, line["case"]), line["text"]))
            for line in CASES["files"][name]["lines"]]


def _cases(kind: str):
    for name, spec in sorted(CASES["files"].items()):
        if f"-{kind}." in name:
            for index, line in enumerate(spec["lines"]):
                yield pytest.param(name, index, id=f"{name.split('-')[0]}-{line['case']}")


def test_fixtures_are_the_recorded_bytes():
    for name, spec in CASES["files"].items():
        import hashlib

        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == spec["sha256"], name


@pytest.mark.parametrize(("name", "index"), [*_cases("arabic"), *_cases("mixed")])
def test_each_line_is_extracted_exactly_in_logical_order(gate, name, index):
    lines = e.load_pdf_documents(str(FIXTURES / name))[0].page_content.split("\n")
    case, expected = _expected(name)[index]
    assert lines[index] == expected, case


@pytest.mark.parametrize("name", sorted(n for n in CASES["files"] if "-english." not in n))
def test_whole_page_is_exact_and_is_what_the_quality_gate_receives(gate, name):
    documents = e.load_pdf_documents(str(FIXTURES / name))
    expected = "\n".join(text for _, text in _expected(name))
    assert [d.page_content for d in documents] == [expected]
    assert gate == [[expected]]


@pytest.mark.parametrize("name", sorted(n for n in CASES["files"] if "-arabic." in n))
def test_digit_forms_are_never_normalised(gate, name):
    text = e.load_pdf_documents(str(FIXTURES / name))[0].page_content
    expected = "\n".join(t for _, t in _expected(name))
    for block in ("0123456789", "٠١٢٣٤٥٦٧٨٩",
                  "۰۱۲۳۴۵۶۷۸۹"):
        assert Counter(c for c in text if c in block) == Counter(c for c in expected if c in block)
    assert Counter(NUMBER.findall(text)) == Counter(NUMBER.findall(expected))


@pytest.mark.parametrize("name", sorted(n for n in CASES["files"] if "-english." in n))
def test_english_only_pages_are_byte_identical_to_pypdf(gate, monkeypatch, name):
    from pypdf import PdfReader

    monkeypatch.setattr(e, "_pdf_page_logical_text", lambda *a, **k: pytest.fail("LTR page was reordered"))
    text = e.load_pdf_documents(str(FIXTURES / name))[0].page_content
    assert text == (PdfReader(str(FIXTURES / name)).pages[0].extract_text() or "").strip()
    assert text == "\n".join(t for _, t in _expected(name))


QUALITY = ROOT / "arabic_pdf_quality"
INDIC = "لا توجد حمى.\nالجرعة ١٢٫٥ ملغ وليست ١٢٥ ملغ.\nالخطوة الأولى: افحص الجرعة.\nالخطوة الثانية: لا تضاعف الجرعة."


@pytest.mark.parametrize(("name", "expected"), [
    ("quartz-arabic.pdf", INDIC),
    ("fpdf-arabic.pdf", INDIC),
    ("fpdf-ascii.pdf", INDIC.replace("١٢٫٥", "12.5").replace("١٢٥", "125")),
])
def test_previously_recorded_shaped_fixtures_now_extract_exactly(gate, name, expected):
    # The 2026-10-04 diagnostic fixtures: pypdf gave `٥٫٢١` / `٥٢١` here.
    assert e.load_pdf_documents(str(QUALITY / name))[0].page_content == expected


def _display(logical: str, base: int) -> list[str]:
    """Forward UAX #9 (L2) for one paragraph, as a renderer would paint it."""
    levels = e._pdf_resolve_levels([e._pdf_bidi_class(c) for c in logical], base)
    items = list(zip(logical, levels, strict=True))
    lowest = base + 1 if base % 2 == 0 else base
    for level in range(max(levels), lowest - 1, -1):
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
    return [unit for unit, _ in items]


@pytest.mark.parametrize("logical", [
    "يعطى 2.5 mg/kg من Ketamine", "درجة الحرارة 38.5°C", "في ثلاثة ملفات PDF: 8 مقاطع",
    "نطاق الهيموغلوبين 13.5-17.5 غ/دل", "الضغط 120/80 ملم زئبق", "تركيز 0.9% كلوريد الصوديوم",
    "خذ 1-2 قرص كل 4-6 ساعات", "تم في عام ١٩٩٨ نشر الدراسة", "Vitamin D 1000 IU يوميا",
    "HbA1c أقل من 7%", "الجرعة: ١٥ ملغ/كغ/يوم", "البوتاسيوم ٣٫٥–٥٫٠", "النسبة ١:١٠٠٠٠",
    "٪٥٠ من المرضى", "pH 7.35-7.45 طبيعي", "درجة الحرارة -5 مئوية", "الجرعة ۱۵ ملغ", "الجرعة 5 10 ملغ",
])
def test_inverse_reordering_round_trips_clinical_strings(logical):
    assert e._pdf_visual_line_to_logical(_display(logical, 1), page_prefers_rtl=True) == logical


@pytest.mark.parametrize("base", [0, 1])
def test_reordering_never_alters_a_number_on_random_lines(base):
    words = ["الجرعة", "ملغ", "يوميا", "من", "إلى", "أو", "لا", "Paracetamol", "mg", "mg/kg", "IL-6", "COVID-19", "°C"]
    rng = random.Random(20261006)
    to_indic = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")

    def number() -> str:
        value = rng.choice(["{a}", "{a}.{b}", "{a}:{b}", "{a}/{b}", "{a}%", "{a}-{b}"]).format(a=rng.randint(0, 999), b=rng.randint(0, 99))
        return value.translate(to_indic).replace(".", "٫").replace("%", "٪") if rng.random() < 0.5 else value

    for _ in range(3000):
        lead = rng.choice(["Dose", "Use"]) if base == 0 else rng.choice(words[:7])
        logical = " ".join([lead] + [rng.choice([rng.choice(words), number()]) for _ in range(rng.randint(1, 6))])
        try:
            got = e._pdf_visual_line_to_logical(_display(logical, base), page_prefers_rtl=bool(base))
        except e._PdfLogicalOrderUnavailable:
            continue  # refusing is allowed; changing a number is not
        assert Counter(NUMBER.findall(got)) == Counter(NUMBER.findall(logical)), logical


def test_a_reordering_that_would_change_a_number_is_refused(monkeypatch):
    painted = _display("الجرعة ١٢٫٥ ملغ", 1)
    monkeypatch.setattr(e, "_pdf_resolve_levels", lambda classes, base, follows_ltr=frozenset(): [1] * len(classes))
    with pytest.raises(e._PdfLogicalOrderUnavailable):
        e._pdf_visual_line_to_logical(painted, page_prefers_rtl=True)


def test_unverifiable_order_on_a_numeric_rtl_page_fails_closed(gate, monkeypatch):
    def unavailable(*args, **kwargs):
        raise e._PdfLogicalOrderUnavailable("unmodelled")

    monkeypatch.setattr(e, "_pdf_page_glyphs", unavailable)
    with pytest.raises(e.DocumentExtractionRejected) as error:
        e.load_pdf_documents(str(FIXTURES / "quartz-numeric-arabic.pdf"))
    assert error.value.code == "extraction_quality_uncertain"
    assert gate == []


def test_unverifiable_order_without_numbers_keeps_the_existing_text(monkeypatch):
    page = type("Page", (), {})()
    monkeypatch.setattr(e, "_pdf_page_logical_text", lambda *a, **k: (_ for _ in ()).throw(e._PdfLogicalOrderUnavailable("x")))
    assert e._pdf_rtl_page_text(page, None, extracted_by_pypdf="ىمح دجوت ال") == "ىمح دجوت ال"


def test_glyph_count_is_bounded():
    from pypdf import PdfReader

    reader = PdfReader(str(FIXTURES / "fpdf-numeric-arabic.pdf"))
    assert len(e._pdf_page_glyphs(reader.pages[0], reader, limit=10_000)) > 50
    with pytest.raises(e.DocumentExtractionRejected) as error:
        e._pdf_page_glyphs(reader.pages[0], reader, limit=50)
    assert error.value.code == "extraction_resource_limit"


def test_bidi_classes_come_from_unicode_not_a_hand_table():
    # Arabic-Indic digits are AN, Persian digits EN, the decimal separator AN.
    assert [e._pdf_bidi_class(c) for c in "١۱٫1"] == [unicodedata.bidirectional(c) for c in "١۱٫1"] == ["AN", "EN", "AN", "EN"]


def test_installed_pypdf_is_exactly_the_pinned_reviewed_version():
    # The repair uses pypdf's private ``pypdf._font.Font``. Any other version makes
    # numeric RTL pages fail closed instead of extracting, so an upgrade must be a
    # visible, reviewed decision: bump the pin in both files and re-run this module.
    import importlib.metadata

    project = Path(__file__).resolve().parents[4]
    pins = {}
    for name in ("requirements-api.txt", "requirements-test.txt"):
        found = re.findall(r"(?m)^pypdf\s*==\s*([0-9][^\s#;]*)\s*$", (project / name).read_text(encoding="utf-8"))
        assert len(found) == 1, f"{name} must pin pypdf exactly once with =="
        pins[name] = found[0]
    assert set(pins.values()) == {"6.19.0"}, pins
    assert importlib.metadata.version("pypdf") == "6.19.0"
    from pypdf._font import Font

    assert callable(Font.from_font_resource)
