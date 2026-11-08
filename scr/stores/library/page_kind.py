"""What a page of a book is, from its structure alone (B14, release 2026-11-08).

The reranker ranked a book's cover, title and table-of-contents pages first
whenever a question named the book: they repeat its name and its chapter
titles.  Those pages answer nothing.  Each page is classified once, on the
CPU, while the file is extracted, and the kind is stored in the extraction
manifest and on every chunk's payload; a search leaves out the kinds
``RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS`` names (``cover``, ``title``,
``copyright``, ``toc``, ``index`` by default).  A multiple-choice page
(``mcq``) is tagged and never excluded.

The rule (CLAUDE.md, 2026-11-05) holds: no word list and nothing keyed on
words.  Every signal is structure -- where the page sits in the book, how
much text it has, how its lines end, whether they run in alphabetical order,
how dense citation markers or year parentheses are, and how option lines
group -- plus two typographic characters (``©`` and an ISBN's digit shape).
Every threshold is a named constant measured on the college's books.

A page the signals cannot settle stays ``body``: the classifier only ever
removes a page it is sure of.  An LLM pass for ambiguous pages
(``RAVEN_LIBRARY_PAGE_KIND_LLM``) is reserved and off (decision D2).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
import re
from typing import Literal, get_args

__all__ = [
    "PAGE_KIND_CLASSIFIER_VERSION",
    "PageKind",
    "PageKindSettings",
    "chunk_page_kind",
    "classify_page",
    "page_kinds_from_manifest",
]

PageKind = Literal["body", "cover", "title", "copyright", "toc", "index", "references", "mcq"]
PAGE_KINDS: frozenset[str] = frozenset(get_args(PageKind))
#: Recorded in the extraction manifest beside the kinds.
PAGE_KIND_CLASSIFIER_VERSION = "structural-v1"

CLASSIFIER_ENV = "RAVEN_LIBRARY_PAGE_KIND_CLASSIFIER"
LLM_ENV = "RAVEN_LIBRARY_PAGE_KIND_LLM"
EXCLUDED_ENV = "RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS"
DEFAULT_EXCLUDED: tuple[str, ...] = ("cover", "title", "copyright", "toc", "index")

# -- structural thresholds ---------------------------------------------------
#: The front matter: the first pages of a book, as a share of its length.
FRONT_SHARE = 0.05
#: The back matter (an index lives there): the last pages, as a share.
BACK_SHARE = 0.15
#: A cover/title page carries very little running text.
SPARSE_PAGE_WORDS = 40
#: A list page (toc, index, references, mcq) needs at least this many lines.
MIN_LIST_LINES = 5
#: Share of lines that must show a list page's signal.
LIST_LINE_SHARE = 0.5
#: An index's line heads must run in alphabetical order this often.
ALPHABETICAL_SHARE = 0.8
#: An option block (A., B), (c) ...) of a multiple-choice page.
MIN_OPTIONS_PER_QUESTION = 3
MIN_QUESTIONS_PER_PAGE = 2

_PAGE_NUMBER_END = re.compile(r"(?:\.{2,}|…+|\s)\s*\d{1,4}\s*$")
_INDEX_LOCATORS = re.compile(r"[,\s]\d{1,4}(?:\s*[-–]\s*\d{1,4})?(?:\s*,\s*\d{1,4}(?:\s*[-–]\s*\d{1,4})?)*\s*$")
_CITATION = re.compile(r"\[\d{1,3}\]|\((?:19|20)\d{2}[a-z]?\)|\b(?:19|20)\d{2}[a-z]?[;.]")
#: An option marker: a Latin or Arabic (abjad order) option letter, then ``.`` or ``)``.
_OPTION_LETTERS = "A-Ea-e\u0623\u0628\u062c\u062f\u0647"
_OPTION = re.compile(r"^\s*(?:\(?[" + _OPTION_LETTERS + r"]\)|[" + _OPTION_LETTERS + r"][.)\-])\s*\S")
_ISBN = re.compile(r"\b97[89][\d\- ]{10,16}\d\b")
_COPYRIGHT_SIGN = "©"


@dataclass(frozen=True, slots=True)
class PageKindSettings:
    classifier_enabled: bool = True
    llm_enabled: bool = False
    excluded_kinds: tuple[str, ...] = DEFAULT_EXCLUDED

    def __post_init__(self) -> None:
        if not isinstance(self.classifier_enabled, bool) or not isinstance(self.llm_enabled, bool):
            raise ValueError(f"{CLASSIFIER_ENV} and {LLM_ENV} must be on or off")
        if any(kind not in PAGE_KINDS - {"body", "mcq"} for kind in self.excluded_kinds):
            raise ValueError(f"{EXCLUDED_ENV} names a page kind that may not be excluded")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "PageKindSettings":
        env = os.environ if environ is None else environ

        def switch(name: str, default: str) -> bool:
            raw = (env.get(name) or default).strip().lower()
            if raw not in {"on", "off"}:
                raise ValueError(f"{name} must be on or off")
            return raw == "on"

        raw_excluded = env.get(EXCLUDED_ENV)
        excluded = DEFAULT_EXCLUDED if raw_excluded is None else tuple(
            sorted({item.strip().lower() for item in raw_excluded.split(",") if item.strip()}))
        return cls(classifier_enabled=switch(CLASSIFIER_ENV, "on"), llm_enabled=switch(LLM_ENV, "off"),
                   excluded_kinds=excluded)


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _share(lines: Sequence[str], pattern: re.Pattern[str]) -> float:
    return sum(1 for line in lines if pattern.search(line)) / len(lines) if lines else 0.0


def _alphabetical_share(lines: Sequence[str]) -> float:
    heads = [line[0].casefold() for line in lines if line[0].isalpha()]
    if len(heads) < MIN_LIST_LINES:
        return 0.0
    ordered = sum(1 for previous, current in zip(heads, heads[1:]) if previous <= current)
    return ordered / (len(heads) - 1)


def _option_groups(lines: Sequence[str]) -> int:
    groups, run = 0, 0
    for line in lines:
        if _OPTION.match(line):
            run += 1
            continue
        if run >= MIN_OPTIONS_PER_QUESTION:
            groups += 1
        run = 0
    return groups + (1 if run >= MIN_OPTIONS_PER_QUESTION else 0)


def classify_page(text: str, *, position: int, page_count: int) -> PageKind:
    """The kind of one page; ``position`` is its 0-based place among ``page_count`` pages."""

    if not isinstance(text, str) or page_count < 1 or not 0 <= position < page_count:
        return "body"
    lines = _lines(text)
    words = len(text.split())
    relative = position / page_count
    front = position < max(2, round(page_count * FRONT_SHARE))
    back = relative >= 1 - BACK_SHARE
    if front and (_COPYRIGHT_SIGN in text or _ISBN.search(text)):
        return "copyright"
    if len(lines) >= MIN_LIST_LINES:
        if _option_groups(lines) >= MIN_QUESTIONS_PER_PAGE:
            return "mcq"
        if _share(lines, _CITATION) >= LIST_LINE_SHARE:
            return "references"
        if back and _share(lines, _INDEX_LOCATORS) >= LIST_LINE_SHARE and _alphabetical_share(lines) >= ALPHABETICAL_SHARE:
            return "index"
        if not back and _share(lines, _PAGE_NUMBER_END) >= LIST_LINE_SHARE:
            return "toc"
    if page_count > 1 and position <= 1 and words <= SPARSE_PAGE_WORDS:
        return "cover" if position == 0 else "title"
    return "body"


def page_kinds_from_manifest(manifest: object) -> dict[int, str]:
    """The non-body page kinds a manifest records (``{}`` for an older one)."""

    records = manifest.get("page_kinds") if isinstance(manifest, Mapping) else None
    kinds: dict[int, str] = {}
    if not isinstance(records, list):
        return kinds
    for record in records:
        page = record.get("page") if isinstance(record, Mapping) else None
        kind = record.get("kind") if isinstance(record, Mapping) else None
        if isinstance(page, int) and not isinstance(page, bool) and page >= 0 and kind in PAGE_KINDS:
            kinds[page] = kind
    return kinds


def chunk_page_kind(pages: Sequence[int] | None, page: int | None, kinds: Mapping[int, str]) -> str:
    """A chunk is ``body`` when any page it spans is; otherwise its first page's kind."""

    spanned = list(pages) if pages else ([page] if page is not None else [])
    if not spanned:
        return "body"
    found = [kinds.get(number, "body") for number in spanned]
    return "body" if "body" in found else found[0]
