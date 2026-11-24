"""Query-time shaping of the ranked hits (plan 2026-11-19 evening, phase 2).

Two pure helpers, each behind its own setting and off by default until measured:

* :func:`cap_per_resource` -- at most ``max_per_resource`` hits of one file among the hits
  above the relevance floor; the extra ones are *deferred*, not dropped, so they come back
  when nothing else above the floor is left (a one-file selection keeps all its hits).
* :func:`classify_chunk_text` -- the *shape* of a chunk: a reference list, or an LMS note
  whose whole text is its title line.  Shapes only (citation layout, line counts), never a
  word list, so it reads every language and file type alike, including web and TXT files
  whose pages the PDF page classifier never sees.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, TypeVar

__all__ = [
    "CHUNK_KIND_CLASSIFIER_ENV",
    "MAX_SOURCES_PER_RESOURCE_ENV",
    "ChunkShape",
    "SourceFilterSettings",
    "cap_per_resource",
    "classify_chunk_text",
]

T = TypeVar("T")
ChunkShape = Literal["references", "title_only"]

MAX_SOURCES_PER_RESOURCE_ENV = "RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE"
CHUNK_KIND_CLASSIFIER_ENV = "RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER"
REFERENCE_MIN_LINES_ENV = "RAVEN_LIBRARY_REFERENCE_MIN_LINES"
REFERENCE_MIN_SHARE_ENV = "RAVEN_LIBRARY_REFERENCE_MIN_SHARE"
TITLE_ONLY_MAX_WORDS_ENV = "RAVEN_LIBRARY_TITLE_ONLY_MAX_WORDS"

# One line of a reference list, by layout: a numbered marker "[12]", a year in brackets
# "(2019)", a journal "2019;34(2)", a DOI, or an author list "Smith, J." / "Smith JA,".
_REFERENCE_LINE = re.compile(
    r"^\s*\[\d{1,3}\]"
    r"|\(\s*(?:1[89]|20)\d{2}[a-z]?\s*\)"
    r"|\b(?:1[89]|20)\d{2}\s*;\s*\d"
    r"|\b(?i:doi)\s*[:.]?\s*(?:org/)?10\.\d{4,}/"
    r"|^\s*[A-Z][a-z'-]+,?\s+[A-Z]{1,3}\.?(?:\s?[A-Z]\.)*\s*[,;]",
)


@dataclass(frozen=True, slots=True)
class SourceFilterSettings:
    """``max_per_resource`` ``None`` and ``classify_chunks`` ``False`` keep today's behaviour."""

    max_per_resource: int | None = None
    classify_chunks: bool = False
    reference_min_lines: int = 3
    reference_min_share: float = 0.5
    title_only_max_words: int = 12

    def __post_init__(self) -> None:
        if self.max_per_resource is not None and (
            isinstance(self.max_per_resource, bool) or not isinstance(self.max_per_resource, int)
            or not 1 <= self.max_per_resource <= 20
        ):
            raise ValueError(f"{MAX_SOURCES_PER_RESOURCE_ENV} must be off or an integer 1..20")
        if not isinstance(self.reference_min_lines, int) or not 2 <= self.reference_min_lines <= 50:
            raise ValueError(f"{REFERENCE_MIN_LINES_ENV} must be an integer 2..50")
        if not 0 < float(self.reference_min_share) <= 1:
            raise ValueError(f"{REFERENCE_MIN_SHARE_ENV} must be above 0 and at most 1")
        if not isinstance(self.title_only_max_words, int) or not 1 <= self.title_only_max_words <= 40:
            raise ValueError(f"{TITLE_ONLY_MAX_WORDS_ENV} must be an integer 1..40")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "SourceFilterSettings":
        def text(name: str) -> str:
            return (environ.get(name) or "").strip().lower()

        cap = text(MAX_SOURCES_PER_RESOURCE_ENV)
        if cap in ("", "off", "0"):
            max_per_resource = None
        elif cap.isascii() and cap.isdigit():
            max_per_resource = int(cap)
        else:
            raise ValueError(f"{MAX_SOURCES_PER_RESOURCE_ENV} must be off or an integer 1..20")
        classifier = text(CHUNK_KIND_CLASSIFIER_ENV)
        if classifier not in ("", "off", "on"):
            raise ValueError(f"{CHUNK_KIND_CLASSIFIER_ENV} must be on or off")

        def number(name: str, default, kind):
            raw = text(name)
            try:
                return default if not raw else kind(raw)
            except ValueError:
                raise ValueError(f"{name} is not a valid number") from None

        return cls(
            max_per_resource=max_per_resource,
            classify_chunks=classifier == "on",
            reference_min_lines=number(REFERENCE_MIN_LINES_ENV, 3, int),
            reference_min_share=number(REFERENCE_MIN_SHARE_ENV, 0.5, float),
            title_only_max_words=number(TITLE_ONLY_MAX_WORDS_ENV, 12, int),
        )

    def evidence(self) -> dict[str, object]:
        """Only what differs from the default, so an unchanged policy keeps its receipt."""

        out: dict[str, object] = {}
        if self.max_per_resource is not None:
            out["max_per_resource"] = self.max_per_resource
        if self.classify_chunks:
            out.update(chunk_classifier="shape-v1", reference_min_lines=self.reference_min_lines,
                       reference_min_share=self.reference_min_share, title_only_max_words=self.title_only_max_words)
        return out


def cap_per_resource(
    items: Iterable[T],
    *,
    resource_of: Callable[[T], object],
    relevance_of: Callable[[T], float | None],
    max_per_resource: int | None,
    min_relevance: float | None,
) -> tuple[T, ...]:
    """``items`` (best first) with each file's hits beyond the cap moved after the others.

    The order is: hits above the floor within their file's cap, then the deferred hits above
    the floor (best first), then everything below the floor in its own order.  So a deferred
    hit still fills a slot nothing else above the floor would take, and the floor itself is
    never crossed.  ``max_per_resource`` ``None`` returns ``items`` unchanged.
    """

    ordered = tuple(items)
    if max_per_resource is None:
        return ordered
    first: list[T] = []
    deferred: list[T] = []
    below: list[T] = []
    counts: dict[object, int] = {}
    for item in ordered:
        relevance = relevance_of(item)
        if min_relevance is not None and (relevance is None or relevance < min_relevance):
            below.append(item)
            continue
        resource = resource_of(item)
        if counts.get(resource, 0) < max_per_resource:
            counts[resource] = counts.get(resource, 0) + 1
            first.append(item)
        else:
            deferred.append(item)
    return (*first, *deferred, *below)


def _words(text: str | None) -> set[str]:
    return set(re.findall(r"\w+", (text or "").lower()))


def classify_chunk_text(
    text: str, *, source_component: str | None, settings: SourceFilterSettings,
    titles: Iterable[str | None] = (),
) -> ChunkShape | None:
    """``references`` for a reference list, ``title_only`` for an LMS note that is only its title.

    A reference list: at least ``reference_min_lines`` non-empty lines and at least
    ``reference_min_share`` of them laid out as a citation.  A title-only note: an LMS
    ``notes`` chunk of one line with at most ``title_only_max_words`` words, every one of them
    from its own ``titles`` (lesson, course, file), so a short note that says something (a
    code, a definition) is never dropped.  Anything else
    (and every chunk when the setting is off) is ``None``.
    """

    if not settings.classify_chunks:
        return None
    lines = [line for line in (text or "").splitlines() if line.strip()]
    title_words = set().union(*(_words(title) for title in titles)) if titles else set()
    if (
        source_component == "notes" and len(lines) == 1 and len(lines[0].split()) <= settings.title_only_max_words
        and _words(lines[0]) and _words(lines[0]) <= title_words
    ):
        return "title_only"
    if len(lines) >= settings.reference_min_lines:
        cited = sum(bool(_REFERENCE_LINE.search(line)) for line in lines)
        if cited / len(lines) >= settings.reference_min_share:
            return "references"
    return None
