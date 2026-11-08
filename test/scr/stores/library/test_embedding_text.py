"""``scr/stores/library/embedding_text.py`` (B6, release 2026-11-08)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from scr.stores.library.embedding_text import (
    MAX_HEADER_TITLE_CHARS,
    EmbeddingTextContext,
    EmbeddingTextSettings,
    embedding_text,
    embedding_text_version,
    header_title,
)


def test_the_header_names_course_chapter_lesson_and_book_in_order():
    context = EmbeddingTextContext("Anatomy", "Week 1", "The heart", "Gray's Anatomy")
    assert embedding_text("It has four chambers.", context, enabled=True) == (
        "Anatomy — Week 1 — The heart — Gray's Anatomy\nIt has four chambers."
    )
    assert embedding_text("It has four chambers.", context, enabled=False) == "It has four chambers."


def test_missing_and_repeated_titles_are_left_out():
    assert EmbeddingTextContext("Anatomy", None, "  ", None).header() == "Anatomy"
    assert EmbeddingTextContext("Anatomy", "Heart", "Heart", None).header() == "Anatomy — Heart"
    assert embedding_text("text", EmbeddingTextContext(), enabled=True) == "text"


def test_a_private_file_never_puts_its_title_in_the_header():
    private = SimpleNamespace(scope="private", course_title="Anatomy", chapter_title=None, lesson_title=None,
                              resource_title="my-notes-final.pdf")
    public = SimpleNamespace(**{**private.__dict__, "scope": "public", "resource_title": "Gray's Anatomy"})
    assert EmbeddingTextContext.for_index(private).header() == "Anatomy"
    assert EmbeddingTextContext.for_index(public).header() == "Anatomy — Gray's Anatomy"


def test_long_titles_are_bounded_once_for_every_header():
    long = "x " * 400
    assert len(header_title(long)) == MAX_HEADER_TITLE_CHARS and header_title(long).endswith("…")


def test_settings_are_off_by_default_and_closed():
    assert EmbeddingTextSettings.from_environment({}) == EmbeddingTextSettings(False, False)
    assert EmbeddingTextSettings.from_environment({"RAVEN_LIBRARY_EMBED_CONTEXT_HEADER": "ON"}).embed_context_header
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_RERANK_CONTEXT_HEADER"):
        EmbeddingTextSettings.from_environment({"RAVEN_LIBRARY_RERANK_CONTEXT_HEADER": "yes"})
    assert embedding_text_version(True) == "context-header-v1"
    assert embedding_text_version(False) == "chunk-only-v1"
