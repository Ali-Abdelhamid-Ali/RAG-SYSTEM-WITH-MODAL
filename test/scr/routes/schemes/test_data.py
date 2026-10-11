"""``scr/routes/schemes/data.py``: the private-file HTTP contract.

Mirror of the scheme module (``test/inventory/non_rag_inventory.py``'s 1:1 rule).
The two ``WebIngestRequest`` tests left with the model and its only route,
``POST /v1/data/web``, in the 2026-10-11 unused-code pass.
"""
from __future__ import annotations

from scr.routes.schemes.data import PrivateFileListResponse, PrivateFileResponse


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
