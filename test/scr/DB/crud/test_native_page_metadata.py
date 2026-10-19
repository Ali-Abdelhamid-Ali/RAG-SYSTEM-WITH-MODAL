"""Persisted page metadata must be complete or explicitly legacy."""
import pytest

from scr.DB.crud.native_answer_evidence import NativeAnswerEvidenceConflict, _stored_page_metadata


@pytest.mark.parametrize("pages,spans", [
    ('null', '[]'), ('[0]', 'null'), ('[0]', None), (None, '[]'),
    (17, '[]'), ('[0]', {}), ('{}', '[]'),
])
def test_malformed_new_provenance_cannot_silently_downgrade_to_legacy(pages, spans):
    with pytest.raises(NativeAnswerEvidenceConflict):
        _stored_page_metadata(page=0, pages_json=pages, source_spans_json=spans)


def test_legacy_known_and_unknown_pages_remain_readable():
    assert _stored_page_metadata(page=0, pages_json=None, source_spans_json=None) == ((0,), ())
    assert _stored_page_metadata(page=None, pages_json=None, source_spans_json=None) == ((), ())


def test_cross_page_provenance_readback_preserves_exact_ranges():
    pages, spans = _stored_page_metadata(
        page=None, pages_json='[0,1]',
        source_spans_json='[{"page":0,"start":0,"end":5},{"page":1,"start":7,"end":13}]',
    )
    assert pages == (0, 1)
    assert [(span.page, span.start, span.end) for span in spans] == [(0, 0, 5), (1, 7, 13)]
