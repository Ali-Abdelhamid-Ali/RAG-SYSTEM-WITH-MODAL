"""Exact contracts for the shared offline chat-memory token estimate.

Document ingestion is excluded from this non-RAG suite.  This module remains
active because ``memory_store`` imports the counter when it bounds native chat
summary, fact, and history context.
"""
from __future__ import annotations

import pytest

from scr.stores.documents.token_count import count_tokens


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("hello", 1),
        ("hello, world!", 4),
        # Arabic letters use the same Unicode word rule as English.  Arabic
        # punctuation and the terminal stop are counted as prompt tokens.
        ("طالب طب، السنة الثانية.", 6),
        # An emoji is a non-word token between two word runs.
        ("A🙂ب", 3),
        ("\n\t", 0),
    ],
)
def test_count_tokens_uses_the_deterministic_unicode_regex_contract(text: str, expected: int) -> None:
    assert count_tokens(text) == expected


def test_count_tokens_counts_combining_marks_conservatively_for_memory_budgeting() -> None:
    # The lightweight offline estimator deliberately has no tokenizer download
    # or model fallback.  Its regex treats the Arabic diacritic as a separate
    # non-word unit, making the memory budget conservative rather than silently
    # under-counting a composed display glyph.
    assert count_tokens("مُ") == 2
