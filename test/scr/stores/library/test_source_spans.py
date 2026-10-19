"""Reject ambiguous or corrupt source maps before durable provenance is used."""
import pytest

from scr.stores.library.contracts import LibraryConflict
from scr.stores.library.source_spans import SourceSpan, normalize_chunk_page_metadata, validate_spans_against_documents


@pytest.mark.parametrize("documents", [
    [{"index": 0, "page": 0, "start": 0, "end": 8}, {"index": 1, "page": 0, "start": 2, "end": 6}],
    [{"index": 0, "page": 0, "start": 0, "end": 11}],
    [{"index": True, "page": 0, "start": 0, "end": 10}],
    [{"index": 2, "page": 0, "start": 0, "end": 10}],
])
def test_invalid_document_map_cannot_certify_an_in_range_span(documents):
    with pytest.raises(LibraryConflict):
        validate_spans_against_documents(spans=(SourceSpan(0, 3, 5),), documents=documents, extracted_length=10)


@pytest.mark.parametrize("spans", [
    [SourceSpan(0, True, 5)],
    [SourceSpan(0, 5, 2)],
    [SourceSpan(0, 0, 5), SourceSpan(0, 4, 7)],
])
def test_dataclass_instances_receive_same_validation_as_json(spans):
    with pytest.raises(LibraryConflict):
        normalize_chunk_page_metadata(page=0, source_spans=spans)


def test_cross_page_map_preserves_join_separator_and_empty_page():
    spans = (SourceSpan(0, 0, 5), SourceSpan(2, 9, 15))
    validate_spans_against_documents(
        spans=spans, extracted_length=15,
        documents=[{"index": 0, "page": 0, "start": 0, "end": 5},
                   {"index": 1, "page": 1, "start": 7, "end": 7},
                   {"index": 2, "page": 2, "start": 9, "end": 15}],
    )
    assert normalize_chunk_page_metadata(page=None, pages=[0, 2], source_spans=spans).pages == (0, 2)
