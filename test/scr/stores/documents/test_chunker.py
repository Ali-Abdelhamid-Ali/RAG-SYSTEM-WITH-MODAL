"""Token-aware chunker boundary tests without an embedding provider."""

from __future__ import annotations

import pytest
from langchain_core.documents import Document

from scr.stores.documents.chunker import LangChainDocumentChunker


def test_chunker_preserves_metadata_and_splits_long_text() -> None:
    chunks = LangChainDocumentChunker(chunk_size=4, chunk_overlap=1).split(
        [Document(page_content="one two three four five six", metadata={"file_id": "fixture"})]
    )

    assert len(chunks) >= 2
    assert all(chunk.metadata["file_id"] == "fixture" for chunk in chunks)
    assert "one" in chunks[0].page_content
    assert any("six" in chunk.page_content for chunk in chunks)


@pytest.mark.parametrize("chunk_size,overlap", [(0, 0), (4, -1), (4, 4)])
def test_chunker_rejects_invalid_boundaries(chunk_size: int, overlap: int) -> None:
    with pytest.raises(ValueError, match="chunk_size"):
        LangChainDocumentChunker(chunk_size=chunk_size, chunk_overlap=overlap)
