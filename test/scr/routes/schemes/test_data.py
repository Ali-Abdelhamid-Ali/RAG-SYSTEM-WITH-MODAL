"""``scr/routes/schemes/data.py``: the private-file HTTP contract.

Mirror of the scheme module (``test/inventory/non_rag_inventory.py``'s 1:1 rule).
``test_web_ingest_request_no_longer_accepts_the_retired_chat_id_field`` moved
here from ``test/scr/routes/test_data.py`` on 2026-10-06, unchanged.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.routes.schemes.data import PrivateFileListResponse, PrivateFileResponse, WebIngestRequest


def test_web_ingest_request_no_longer_accepts_the_retired_chat_id_field() -> None:
    """D17: ``chat_id`` fed only the retired legacy branch, and the bridge never sent it.

    The model stays ``extra="forbid"``, so a body still carrying it is refused
    at validation (422) instead of being silently dropped.
    """

    assert "chat_id" not in WebIngestRequest.model_fields
    with pytest.raises(ValueError):
        WebIngestRequest.model_validate({"url": "https://example.invalid/x", "chat_id": "c-1"})


def test_web_ingest_request_requires_an_http_url_and_bounds_its_optional_metadata() -> None:
    accepted = WebIngestRequest.model_validate({"url": "https://example.invalid/page"})
    assert (accepted.course_ref, accepted.chapter_ref, accepted.title, accepted.idempotency_key) == (
        None, None, None, None,
    )
    for body in (
        {"url": "ftp://example.invalid/file"},
        {"url": "not a url"},
        {"url": "https://example.invalid/x", "idempotency_key": "x" * 15},
        {"url": "https://example.invalid/x", "idempotency_key": "x" * 129},
        {"url": "https://example.invalid/x", "course_ref": ""},
        {"url": "https://example.invalid/x", "title": "t" * 513},
    ):
        with pytest.raises(ValidationError):
            WebIngestRequest.model_validate(body)


def test_private_file_list_reads_attributes_and_defaults_to_an_empty_unknown_page() -> None:
    class Row:
        file_id = "f-1"
        filename = "notes.pdf"
        storage_mode = "library"
        created_at = "2026-10-06T00:00:00Z"
        status = "ready"

    item = PrivateFileResponse.model_validate(Row())
    assert (item.file_id, item.token_count, item.content_type, item.origin_chat_id) == ("f-1", None, None, None)
    first, second = PrivateFileListResponse(), PrivateFileListResponse()
    assert (first.items, first.next_cursor, first.total) == ([], None, None)
    assert first.items is not second.items
