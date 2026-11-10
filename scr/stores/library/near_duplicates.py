"""Near-duplicate excerpts are kept once (Harness² L9, 2026-11-10).

Production answers repeated a sentence when two kept excerpts held the same
text (``o01``: "لا يقل عن 2.2 مليار [S1]… [S2]", repetition 0.42; ``sd120``).
Two excerpts are near duplicates when the Jaccard overlap of their word
shingles reaches a threshold (``RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD``).
Ranked order is kept and the first of each group stays, so a dropped
duplicate frees its slot for the next distinct excerpt.  Structural only: the
words are compared as tokens, never matched against a list.
"""
from __future__ import annotations

import re
from typing import Callable, Iterable, TypeVar

__all__ = ["SHINGLE_WORDS", "distinct", "shingle_overlap", "split_distinct"]

#: Words per shingle: long enough that common phrases do not make two
#: different passages look alike, short enough to catch a reflowed copy.
SHINGLE_WORDS = 5

_WORD = re.compile(r"\w+", re.UNICODE)

T = TypeVar("T")


def _shingles(text: str) -> frozenset[tuple[str, ...]]:
    words = [word.casefold() for word in _WORD.findall(text)]
    if len(words) < SHINGLE_WORDS:
        return frozenset({tuple(words)}) if words else frozenset()
    return frozenset(tuple(words[index:index + SHINGLE_WORDS]) for index in range(len(words) - SHINGLE_WORDS + 1))


def shingle_overlap(first: str, second: str) -> float:
    """The Jaccard overlap (0..1) of the two texts' word shingles."""

    left, right = _shingles(first), _shingles(second)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def split_distinct(
    items: Iterable[T], *, text_of: Callable[[T], str], threshold: float | None, limit: int | None = None,
) -> tuple[tuple[T, ...], tuple[T, ...]]:
    """``(kept, skipped)``: ``items`` in order without near duplicates of a kept one, up to ``limit``.

    ``skipped`` holds the near duplicates passed over before ``limit`` was
    reached (a trace records why each was dropped).  ``threshold`` ``None``
    keeps every item (the check is off).
    """

    kept: list[T] = []
    skipped: list[T] = []
    kept_shingles: list[frozenset[tuple[str, ...]]] = []
    for item in items:
        if limit is not None and len(kept) >= limit:
            break
        if threshold is None:
            kept.append(item)
            continue
        shingles = _shingles(text_of(item))
        if any(
            shingles and other and len(shingles & other) / len(shingles | other) >= threshold
            for other in kept_shingles
        ):
            skipped.append(item)
            continue
        kept.append(item)
        kept_shingles.append(shingles)
    return tuple(kept), tuple(skipped)


def distinct(
    items: Iterable[T], *, text_of: Callable[[T], str], threshold: float | None, limit: int | None = None,
) -> tuple[T, ...]:
    """``items`` in order, without any whose text is a near duplicate of one already kept, up to ``limit``."""

    return split_distinct(items, text_of=text_of, threshold=threshold, limit=limit)[0]
