"""``scr/stores/library/page_kind.py`` (B14, release 2026-11-08): structure only, Arabic and English."""
from __future__ import annotations

import pytest

from scr.stores.library.page_kind import (
    PageKindSettings, chunk_page_kind, classify_page, page_kinds_from_manifest,
)

BODY_EN = ("The optic nerve carries visual information from the retina to the brain. " * 8).strip()
BODY_AR = ("ينقل العصب البصري المعلومات من الشبكية إلى الدماغ عبر التصالب البصري. " * 8).strip()


def test_a_sparse_first_and_second_page_are_cover_and_title():
    assert classify_page("Clinical Ophthalmology\nEighth Edition", position=0, page_count=300) == "cover"
    assert classify_page("طب العيون السريري\nالطبعة الثامنة", position=1, page_count=300) == "title"
    assert classify_page(BODY_EN, position=0, page_count=300) == "body"


@pytest.mark.parametrize("text", [
    "All rights reserved © 2020 Elsevier\nISBN 978-0-7020-7711-1",
    "حقوق الطبع محفوظة © ٢٠٢٠\nISBN 978-9953-0-1234-5",
])
def test_front_matter_with_a_copyright_sign_or_isbn_is_copyright(text):
    assert classify_page(text, position=2, page_count=300) == "copyright"
    assert classify_page(text, position=150, page_count=300) == "body"


def test_a_table_of_contents_is_lines_ending_in_page_numbers():
    english = "\n".join(f"Chapter {n} Topic name ........ {n * 12}" for n in range(1, 9))
    arabic = "\n".join(f"الفصل {n} عنوان الموضوع {n * 12}" for n in range(1, 9))
    assert classify_page(english, position=4, page_count=300) == "toc"
    assert classify_page(arabic, position=5, page_count=300) == "toc"


def test_an_alphabetical_back_matter_list_with_locators_is_an_index():
    english = "\n".join(f"{head}term, {n}, {n + 40}-{n + 42}" for n, head in
                        zip(range(10, 90, 10), "abcdefgh"))
    arabic = "\n".join(f"{head} مصطلح، {n}، {n + 3}" for n, head in zip(range(10, 90, 10), "ابتثجحخد"))
    assert classify_page(english, position=290, page_count=300) == "index"
    assert classify_page(arabic, position=295, page_count=300) == "index"


def test_dense_citations_are_references_and_option_groups_are_mcq():
    refs = "\n".join(f"[{n}] Author A, Author B. Title of a study. J Eye. ({1990 + n})" for n in range(1, 8))
    assert classify_page(refs, position=280, page_count=300) == "references"
    mcq_en = "\n".join(["1. Which nerve?", "A. optic", "B. facial", "C. vagus", "D. ulnar",
                        "2. Which layer?", "A. one", "B. two", "C. three"])
    mcq_ar = "\n".join(["١. أي عصب؟", "أ) البصري", "ب) الوجهي", "ج) المبهم",
                        "٢. أي طبقة؟", "أ) الأولى", "ب) الثانية", "ج) الثالثة"])
    assert classify_page(mcq_en, position=100, page_count=300) == "mcq"
    assert classify_page(mcq_ar, position=100, page_count=300) == "mcq"


def test_ordinary_pages_stay_body():
    for text in (BODY_EN, BODY_AR, "", "short"):
        assert classify_page(text, position=150, page_count=300) == "body"
    assert classify_page("one page only", position=0, page_count=1) == "body"


def test_a_chunk_is_body_when_any_page_is_and_manifests_read_back():
    kinds = page_kinds_from_manifest({"page_kinds": [{"page": 0, "kind": "cover"}, {"page": 3, "kind": "toc"},
                                                     {"page": 9, "kind": "unknown"}, {"page": -1, "kind": "toc"}]})
    assert kinds == {0: "cover", 3: "toc"}
    assert chunk_page_kind((3, 4), None, kinds) == "body"
    assert chunk_page_kind(None, 3, kinds) == "toc" and chunk_page_kind(None, None, kinds) == "body"
    assert page_kinds_from_manifest({}) == {} and page_kinds_from_manifest(None) == {}


def test_settings_default_to_structural_on_llm_off_and_the_five_excluded_kinds():
    settings = PageKindSettings.from_environment({})
    assert (settings.classifier_enabled, settings.llm_enabled) == (True, False)
    assert settings.excluded_kinds == ("cover", "title", "copyright", "toc", "index")
    assert PageKindSettings.from_environment({"RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS": ""}).excluded_kinds == ()
    with pytest.raises(ValueError, match="may not be excluded"):
        PageKindSettings.from_environment({"RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS": "mcq"})
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_PAGE_KIND_LLM"):
        PageKindSettings.from_environment({"RAVEN_LIBRARY_PAGE_KIND_LLM": "maybe"})
