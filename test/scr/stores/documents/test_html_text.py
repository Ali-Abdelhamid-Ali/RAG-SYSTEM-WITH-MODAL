"""Mirror tests for ``scr/stores/documents/html_text.py`` (M13, T9)."""

from __future__ import annotations

import ast
import json
import time
from hashlib import sha256
from pathlib import Path

import pytest

from scr.stores.documents import html_text
from scr.stores.documents.html_text import (
    LESSON_NOTES_CONTENT_TYPE,
    LESSON_NOTES_FILENAME,
    MAX_LESSON_BODY_BYTES,
    LessonBodyRejected,
    build_lesson_notes_file,
    lesson_body_to_text,
)

ARABIC_MARKDOWN = """# مقدمة في **طب العيون**

الشبكية (Retina) طبقة رقيقة. حدة الإبصار ٢٠/٢٠ عند ٣٥ مريضًا.
مُقْلَةُ العَيْنِ

- القرنية _شفافة_
- [العدسة](/files/lens.pdf)
"""


def test_arabic_markdown_keeps_diacritics_digits_and_structure():
    result = lesson_body_to_text(ARABIC_MARKDOWN, "markdown")

    assert result.text.splitlines() == [
        "مقدمة في طب العيون",
        "",
        "الشبكية (Retina) طبقة رقيقة. حدة الإبصار ٢٠/٢٠ عند ٣٥ مريضًا.",
        "مُقْلَةُ العَيْنِ",
        "",
        "- القرنية شفافة",
        "- العدسة",
    ]
    # Tashkeel and Arabic-Indic digits survive byte for byte (NFC only).
    assert "مُقْلَةُ العَيْنِ" in result.text
    assert "٢٠/٢٠" in result.text
    assert "/files/lens.pdf" not in result.text


def test_english_html_keeps_headings_lists_tables_and_image_alt():
    body = (
        "<h2>Glaucoma</h2>\n<p>Raised   intraocular<br>pressure.</p>\n"
        "<ul>\n  <li>Open angle</li>\n  <li>Closed angle<ul><li>acute</li></ul></li>\n</ul>"
        '<ol start="3"><li>three</li><li>four</li></ol>'
        "<table><tr><th>Drug</th><th>Class</th></tr><tr><td>Timolol</td><td>Beta blocker</td></tr></table>"
        '<img src="/files/disc.png" alt="Cupped optic disc"><img src="/files/no-alt.png">'
        '<p>See <a href="https://example.com/a/very/long/path/to/a/resource/that/is/not/text">the guideline</a>.</p>'
    )

    assert lesson_body_to_text(body, "html").text.splitlines() == [
        "Glaucoma",
        "",
        "Raised intraocular",
        "pressure.",
        "",
        "- Open angle",
        "- Closed angle",
        "- acute",
        "",
        "3. three",
        "4. four",
        "",
        "Drug | Class",
        "Timolol | Beta blocker",
        "",
        "Cupped optic disc",
        "",
        "See the guideline.",
    ]


def test_markdown_with_embedded_html_strips_both_syntaxes():
    body = (
        "## Cornea\n\n"
        "<p>The <b>cornea</b> is <i>avascular</i>.</p>\n\n"
        "| Layer | Notes |\n|---|:---:|\n| Epithelium | regenerates |\n\n"
        "![Slit lamp view](/files/slit.png)\n\n"
        "> A quote with ***strong emphasis*** and ~~old~~ text\n\n"
        "1) first\n2) second\n\n"
        "Keep snake_case_name and 2*3*4 as written, and `code *x*`.\n\n"
        "```\n<b>literal *code*</b>\n```\n\n"
        "[ref]: https://example.com/reference\n"
        "---\n"
    )

    assert lesson_body_to_text(body, "markdown").text.splitlines() == [
        "Cornea",
        "",
        "The cornea is avascular.",
        "",
        "Layer | Notes",
        "Epithelium | regenerates",
        "",
        "Slit lamp view",
        "",
        "A quote with strong emphasis and old text",
        "",
        "1. first",
        "2. second",
        "",
        "Keep snake_case_name and 2*3*4 as written, and code *x*.",
        "",
        # Fenced code is text: its markup is shown, not parsed.
        "<b>literal *code*</b>",
    ]


def test_editorjs_blocks_come_out_in_order():
    content = json.dumps({
        "time": 1,
        "blocks": [
            {"type": "header", "data": {"text": "الملتحمة", "level": 2}},
            {"type": "paragraph", "data": {"text": "التهاب <b>الملتحمة</b> شائع."}},
            {"type": "list", "data": {"style": "ordered", "items": [
                "بكتيري",
                {"content": "فيروسي", "items": [{"content": "غدي", "items": []}]},
            ]}},
            {"type": "quote", "data": {"text": "اغسل يديك", "caption": "الإرشادات"}},
            {"type": "table", "data": {"content": [["العرض", "السبب"], ["إفراز", "بكتيري"]]}},
            {"type": "delimiter", "data": {}},
            {"type": "unknown-plugin", "data": {"text": "ignored"}},
            {"type": "paragraph", "data": {"text": "<script>alert(1)</script>نهاية"}},
        ],
    }, ensure_ascii=False)

    assert lesson_body_to_text(content, "editorjs_text").text.splitlines() == [
        "الملتحمة",
        "",
        "التهاب الملتحمة شائع.",
        "",
        "1. بكتيري",
        "2. فيروسي",
        "1. غدي",
        "",
        "اغسل يديك",
        "",
        "الإرشادات",
        "",
        "العرض | السبب",
        "إفراز | بكتيري",
        "",
        "نهاية",
    ]


@pytest.mark.parametrize("content", ["{not json", "42", '{"blocks": "x"}'])
def test_invalid_editorjs_is_refused_with_a_closed_code(content):
    with pytest.raises(LessonBodyRejected) as raised:
        lesson_body_to_text(content, "editorjs_text")
    assert raised.value.code == "lesson_body_invalid_editorjs"
    assert content not in str(raised.value)


@pytest.mark.parametrize("body_format", ["html", "markdown"])
def test_script_style_iframe_and_object_never_reach_the_text(body_format):
    body = (
        "<p>safe</p><script>steal('SECRET-1')</script><style>.x{color:red}</style>"
        "<iframe src='https://evil.example'>SECRET-2</iframe><object data='x'>SECRET-3</object>"
        "<embed src='x'><noscript>SECRET-4</noscript><SCRIPT type='module'>SECRET-5</SCRIPT>"
        "<!-- SECRET-6 --><svg><text>SECRET-7</text></svg>"
    )

    text = lesson_body_to_text(body, body_format).text

    assert text == "safe"


@pytest.mark.parametrize("body", ["", "   \n\t ", "<p> </p><script>x</script>", '<img src="/files/a.png">'])
@pytest.mark.parametrize("body_format", ["html", "markdown"])
def test_an_empty_body_is_not_staged(body, body_format):
    result = lesson_body_to_text(body, body_format)

    assert (result.text, result.char_count) == ("", 0)
    assert result.is_empty
    assert build_lesson_notes_file(body, body_format) is None


def test_empty_editorjs_content_is_not_staged():
    assert build_lesson_notes_file("", "editorjs_text") is None
    assert build_lesson_notes_file('{"blocks": []}', "editorjs_text") is None


def test_a_short_body_is_still_staged():
    notes = build_lesson_notes_file("<p>قصير</p>", "html")

    assert notes is not None
    assert notes.content == "قصير".encode("utf-8")
    assert notes.lesson_text.char_count == 4


def test_a_body_over_the_limit_is_refused_before_parsing(monkeypatch):
    def parser_must_not_run(*_args, **_kwargs):
        raise AssertionError("parsed an oversized body")

    monkeypatch.setattr(html_text, "BeautifulSoup", parser_must_not_run)
    oversized = "ع" * (MAX_LESSON_BODY_BYTES // 2 + 1)  # two UTF-8 bytes each

    with pytest.raises(LessonBodyRejected) as raised:
        lesson_body_to_text(oversized, "markdown")
    assert raised.value.code == "lesson_body_too_large"
    assert MAX_LESSON_BODY_BYTES == 512 * 1024


def test_a_body_exactly_at_the_limit_is_accepted():
    body = "a" * MAX_LESSON_BODY_BYTES

    assert lesson_body_to_text(body, "html").char_count == MAX_LESSON_BODY_BYTES


@pytest.mark.parametrize(
    ("body", "body_format", "code"),
    [
        (None, "html", "lesson_body_not_text"),
        (b"<p>x</p>", "html", "lesson_body_not_text"),
        ("x\ud800", "html", "lesson_body_not_text"),
        ("<p>x</p>", "docx", "lesson_body_format_unsupported"),
    ],
)
def test_non_text_bodies_and_unknown_formats_are_refused(body, body_format, code):
    with pytest.raises(LessonBodyRejected) as raised:
        lesson_body_to_text(body, body_format)
    assert raised.value.code == code


def test_rejection_codes_are_a_closed_vocabulary():
    assert LessonBodyRejected("m", code="anything else").code == "lesson_body_not_text"


def test_digest_is_stable_and_equals_the_staged_bytes_digest():
    first = lesson_body_to_text(ARABIC_MARKDOWN, "markdown")
    second = lesson_body_to_text(ARABIC_MARKDOWN.replace("\n", "\r\n"), "markdown")

    assert first == second
    assert first.digest == sha256(first.text.encode("utf-8")).hexdigest()
    # Pinned: a change here means every lesson re-indexes; bump LESSON_TEXT_VERSION.
    assert first.digest == "0ea9f3f3d782babb7548e9b4b275fbe0d459f0c02200a836910173510d7bf24c"
    notes = build_lesson_notes_file(ARABIC_MARKDOWN, "markdown")
    assert notes is not None
    assert sha256(notes.content).hexdigest() == first.digest
    assert lesson_body_to_text(ARABIC_MARKDOWN + "\nإضافة", "markdown").digest != first.digest


def test_the_notes_file_is_what_library_api_accepts_for_a_txt_original():
    notes = build_lesson_notes_file("<h1>Retina</h1><p>Rods &amp; cones</p>", "html")

    assert notes is not None
    assert (notes.filename, notes.content_type, notes.source_media_type) == (
        LESSON_NOTES_FILENAME,
        LESSON_NOTES_CONTENT_TYPE,
        "text/html",
    )
    assert (LESSON_NOTES_FILENAME, LESSON_NOTES_CONTENT_TYPE) == ("notes.txt", "text/plain")
    assert notes.content.decode("utf-8") == "Retina\n\nRods & cones"
    assert b"\x00" not in notes.content
    assert build_lesson_notes_file("x", "markdown").source_media_type == "text/markdown"
    assert build_lesson_notes_file('{"blocks":[{"type":"paragraph","data":{"text":"x"}}]}', "editorjs_text").source_media_type == "application/json"


def test_invisible_controls_long_urls_and_nul_are_removed_but_zwnj_and_short_urls_stay():
    body = (
        "<p>‫نص‬ ‏مع‎ علامات​﻿ و‌مي</p>\x00"
        "<p>see https://example.com/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p and who.int/eye</p>"
    )

    assert lesson_body_to_text(body, "html").text == "نص مع علامات و‌مي\n\nsee and who.int/eye"


def test_deeply_nested_markup_does_not_recurse():
    body = "<div>" * 40000 + "deep" + "</div>" * 40000

    assert lesson_body_to_text(body, "html").text == "deep"


def test_the_module_never_imports_a_network_client():
    tree = ast.parse(Path(html_text.__file__).read_text(encoding="utf-8"))
    imported = {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    roots = {name.split(".")[0] for name in imported}

    assert roots <= {"__future__", "html", "json", "re", "unicodedata", "dataclasses", "hashlib", "typing", "bs4"}


# --------------------------------------------------------------------------
# Review fixes (M13 T9 review, 2026-10-12)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "Visual acuity <CF at 1m in the right eye.\n\nNext paragraph.",
            "Visual acuity <CF at 1m in the right eye.\n\nNext paragraph.",
        ),
        ("VA <HM in the left eye, <PL after trauma.\n\nPlan.", "VA <HM in the left eye, <PL after trauma.\n\nPlan."),
        (
            "IOP <21 mmHg and a<b, and x < y then <b>bold</b> stays.\n\nNext.",
            "IOP <21 mmHg and a<b, and x < y then bold stays.\n\nNext.",
        ),
        ("values<Normal range here. More text here.", "values<Normal range here. More text here."),
        (
            "if IOP<normal then treat glaucoma.\n\nSecond para",
            "if IOP<normal then treat glaucoma.\n\nSecond para",
        ),
        ("<placeholder> for the drug name, then text.", "<placeholder> for the drug name, then text."),
        ("ضغط العين <٢١ ملم زئبق\n\nالفقرة التالية", "ضغط العين <٢١ ملم زئبق\n\nالفقرة التالية"),
    ],
)
def test_a_less_than_sign_in_markdown_text_never_swallows_what_follows(body, expected):
    assert lesson_body_to_text(body, "markdown").text == expected


def test_known_tags_and_closed_comments_are_still_markup_in_markdown():
    body = "a <span class='x'>b</span> <!-- hidden --> c <script>x()</script>\n\n<p>d</p>"

    assert lesson_body_to_text(body, "markdown").text == "a b c\n\nd"


def test_an_unterminated_comment_in_markdown_does_not_swallow_the_rest():
    body = "before <!-- not closed\n\nafter"

    assert lesson_body_to_text(body, "markdown").text == "before <!-- not closed\n\nafter"


def test_code_in_markdown_is_text_including_its_angle_brackets():
    body = "Use `a<b>c` inline.\n\n```\nif a<b and c>d:\n    <x>\n```\n\nafter <CF"

    assert lesson_body_to_text(body, "markdown").text.splitlines() == [
        "Use a<b>c inline.",
        "",
        "if a<b and c>d:",
        "<x>",
        "",
        "after <CF",
    ]


def test_an_autolink_keeps_its_address():
    body = "See <https://who.int/eye> or write to <clinic@example.org>."

    assert lesson_body_to_text(body, "markdown").text == "See https://who.int/eye or write to clinic@example.org."


def test_markdown_escapes_are_literal_characters_not_emphasis():
    body = "Use \\*not emphasis\\* here, a \\_b\\_ c, \\<b> and \\# sign."

    assert lesson_body_to_text(body, "markdown").text == "Use *not emphasis* here, a _b_ c, <b> and # sign."


def test_a_long_url_glued_to_arabic_text_does_not_take_the_word_with_it():
    body = "انظر https://example.com/" + "a" * 60 + "النص بعده"

    assert lesson_body_to_text(body, "markdown").text == "انظر النص بعده"
    assert lesson_body_to_text(f"<p>{body}</p>", "html").text == "انظر النص بعده"


def test_table_separators_follow_the_written_cells():
    body = (
        "<table><tr><td></td><td>first</td><td></td><td>second</td></tr>"
        "<tr><td><table><tr><td>a</td><td>b</td></tr><tr><td>x</td><td>y</td></tr></table></td><td>z</td></tr>"
        "</table>"
    )

    assert lesson_body_to_text(body, "html").text.splitlines() == ["first | second", "a | b", "x | y", "z"]


def test_empty_list_items_write_no_lone_marker():
    body = "<ul><li></li><li>kept</li><li> <img src='/x.png'> </li></ul><ol><li></li><li>two</li></ol>"

    assert lesson_body_to_text(body, "html").text.splitlines() == ["- kept", "", "2. two"]


def test_editorjs_numeric_cells_and_text_items_are_kept_and_empty_items_dropped():
    content = json.dumps({"blocks": [
        {"type": "table", "data": {"content": [[1, "x"], ["a", 2.5], ["", ""], [True, "y"]]}},
        {"type": "list", "data": {"items": [{"text": "t1"}, "", {"content": ""}, "z"]}},
    ]})

    assert lesson_body_to_text(content, "editorjs_text").text.splitlines() == [
        "1 | x",
        "a | 2.5",
        "y",
        "",
        "- t1",
        "- z",
    ]


def test_the_invisible_characters_are_written_as_escapes_in_the_source():
    source = Path(html_text.__file__).read_text(encoding="utf-8")
    invisible = set("\u00a0\u00ad\u061c\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069\ufeff")

    assert not invisible & set(source)
    assert {ch for ch in invisible - {"\u00a0"} if html_text._INVISIBLE.fullmatch(ch)} == invisible - {"\u00a0"}
    assert html_text._INVISIBLE.fullmatch("\u200c") is None and html_text._INVISIBLE.fullmatch("\u200d") is None


def _at_the_limit(unit: str) -> str:
    return (unit * (MAX_LESSON_BODY_BYTES // len(unit.encode("utf-8"))))[:MAX_LESSON_BODY_BYTES]


# Each of these took more than 60 s (or 16 s for "[a](") before the review
# fix; the bound is generous so a slow CI machine does not flake.
@pytest.mark.parametrize(
    ("unit", "body_format"),
    [
        ("[", "markdown"),
        ("[a ", "markdown"),
        ("[a](", "markdown"),
        ("![", "markdown"),
        ("_a ", "markdown"),
        ("*a ", "markdown"),
        ("**a ", "markdown"),
        ("~~a ", "markdown"),
        ("`a ", "markdown"),
        ("<!-- ", "markdown"),
        ("<CF ", "markdown"),
        ("<b ", "markdown"),
        ("\\* ", "markdown"),
        ("<li>x</li>", "html"),
    ],
)
def test_a_pathological_body_at_the_limit_is_linear(unit, body_format):
    body = _at_the_limit(unit)
    if unit == "<li>x</li>":
        body = "<ol>" + _at_the_limit(unit)[: MAX_LESSON_BODY_BYTES - 10] + "</ol>"

    started = time.perf_counter()
    lesson_body_to_text(body, body_format)

    assert time.perf_counter() - started < 5.0
