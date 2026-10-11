"""Immutable page provenance for extracted library chunks.

Offsets are character offsets into the version's joined ``extracted_text``.
They deliberately use the same source-global convention as the semantic
chunk-preview path, so a chunk that crosses pages can be reconstructed without
pretending it belongs to one page.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from .contracts import LibraryConflict


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """One non-empty source-global range, optionally tied to a page."""

    page: int | None
    start: int
    end: int

    def as_dict(self) -> dict[str, int | None]:
        return {"page": self.page, "start": self.start, "end": self.end}


@dataclass(frozen=True, slots=True)
class ChunkPageMetadata:
    """Page metadata copied unchanged from one immutable chunk snapshot."""

    page: int | None
    pages: tuple[int, ...]
    source_spans: tuple[SourceSpan, ...]


def read_chunk_page_metadata(metadata: object) -> ChunkPageMetadata:
    """Read trusted extractor metadata and synthesize the legacy v2 shape.

    Old chunkers supplied only ``page``.  They remain valid, with a singleton
    ``pages`` tuple and no inferred offsets.  New metadata is deliberately
    strict so a malformed page span cannot become durable provenance.
    """

    values = metadata if isinstance(metadata, Mapping) else {}
    return normalize_chunk_page_metadata(
        page=values.get("page"), pages=values.get("pages"), source_spans=values.get("source_spans")
    )


def normalize_chunk_page_metadata(
    *, page: object, pages: object = None, source_spans: object = None
) -> ChunkPageMetadata:
    """Validate explicit values and synthesize a singleton legacy page list."""

    page = _page(page)
    pages = () if pages is None and page is None else (page,) if pages is None else _pages(pages)
    spans = () if source_spans is None else _spans(source_spans)
    _validate_relationship(page=page, pages=pages, spans=spans)
    return ChunkPageMetadata(page=page, pages=pages, source_spans=spans)


def read_manifest_chunk_page_metadata(record: object) -> ChunkPageMetadata:
    """Read one manifest record, accepting the historical page-only shape."""

    if not isinstance(record, Mapping):
        raise LibraryConflict("library retained chunk manifest is invalid")
    return read_chunk_page_metadata(record)


def validate_spans_against_documents(
    *,
    spans: Sequence[SourceSpan],
    documents: Iterable[object],
    extracted_length: int,
) -> None:
    """Ensure page spans lie in the retained normalized-document boundaries.

    A span must be contained in exactly one normalized document with the same
    page value.  This catches bogus source-global offsets and page relabeling
    before a newly staged manifest is written or a v3 retained snapshot is
    reindexed.
    """

    if isinstance(extracted_length, bool) or not isinstance(extracted_length, int) or extracted_length < 0:
        raise LibraryConflict("library source spans are invalid")
    boundaries = []
    previous_end = 0
    for index, value in enumerate(documents):
        boundary = _document_boundary(value)
        if type(value["index"]) is not int or value["index"] != index:
            raise LibraryConflict("library retained document manifest is invalid")
        _page_number, start, end = boundary
        if start < previous_end or end > extracted_length:
            raise LibraryConflict("library retained document boundaries are invalid")
        boundaries.append(boundary)
        previous_end = end
    for span in spans:
        if span.end > extracted_length or not any(
            page == span.page and start <= span.start and span.end <= end
            for page, start, end in boundaries
        ):
            raise LibraryConflict("library source spans do not match retained documents")


def _page(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LibraryConflict("library chunk page metadata is invalid")
    return value


def _pages(value: object) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)):
        raise LibraryConflict("library chunk pages metadata is invalid")
    pages = tuple(_page(item) for item in value)
    if any(item is None for item in pages) or len(set(pages)) != len(pages) or tuple(sorted(pages)) != pages:
        raise LibraryConflict("library chunk pages metadata is invalid")
    return tuple(item for item in pages if item is not None)


def _spans(value: object) -> tuple[SourceSpan, ...]:
    if not isinstance(value, (list, tuple)):
        raise LibraryConflict("library chunk source spans are invalid")
    result: list[SourceSpan] = []
    for item in value:
        if isinstance(item, SourceSpan):
            item = item.as_dict()
        if not isinstance(item, Mapping) or set(item) != {"page", "start", "end"}:
            raise LibraryConflict("library chunk source spans are invalid")
        page = _page(item.get("page"))
        start, end = item.get("start"), item.get("end")
        if (
            isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(end, int)
            or start < 0 or end <= start
        ):
            raise LibraryConflict("library chunk source spans are invalid")
        if result and start < result[-1].end:
            raise LibraryConflict("library chunk source spans overlap or are unordered")
        result.append(SourceSpan(page=page, start=start, end=end))
    return tuple(result)


def _validate_relationship(*, page: int | None, pages: tuple[int, ...], spans: tuple[SourceSpan, ...]) -> None:
    if len(pages) > 1 and page is not None:
        raise LibraryConflict("cross-page chunk must not claim one page")
    if len(pages) == 1 and page != pages[0]:
        raise LibraryConflict("library chunk page metadata is inconsistent")
    if not pages and page is not None:
        raise LibraryConflict("library chunk page metadata is inconsistent")
    if spans:
        spanned_pages = tuple(dict.fromkeys(span.page for span in spans if span.page is not None))
        if pages != spanned_pages:
            raise LibraryConflict("library chunk page spans are inconsistent")


def _document_boundary(value: object) -> tuple[int | None, int, int]:
    if not isinstance(value, Mapping) or set(value) != {"index", "start", "end", "page"}:
        raise LibraryConflict("library retained document manifest is invalid")
    page = _page(value.get("page"))
    start, end = value.get("start"), value.get("end")
    if (
        isinstance(start, bool) or isinstance(end, bool)
        or not isinstance(start, int) or not isinstance(end, int)
        or start < 0 or end < start
    ):
        raise LibraryConflict("library retained document manifest is invalid")
    return page, start, end
