"""Stateless ingestion graph behavior using only temporary local text."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.documents import Document

from scr.stores.documents.chunker import LangChainDocumentChunker
import scr.stores.documents.ingestion_graph as ingestion_graph
from scr.stores.documents.ingestion_graph import _normalize_documents, build_document_ingestion_graph


def test_ingestion_graph_normalizes_and_chunks_local_text(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("first paragraph\n\nsecond paragraph", encoding="utf-8")
    graph = build_document_ingestion_graph(
        chunker=LangChainDocumentChunker(chunk_size=2, chunk_overlap=1)
    )

    result = graph.invoke({"source": str(source), "content_type": "text/plain", "requested_kind": "auto"})

    assert result["input_kind"] == "text"
    assert [item.page_content for item in result["normalized_documents"]] == [
        "first paragraph\n\nsecond paragraph"
    ]
    assert len(result["chunks"]) >= 2
    assert all(chunk.metadata["loader"] == "text" for chunk in result["chunks"])


def test_explicit_processing_timeout_applies_to_post_chunk_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A semantic graph may use its separately validated 1800-second budget."""
    source = tmp_path / "source.txt"
    source.write_text("One source sentence.", encoding="utf-8")
    clock = {"value": 0.0}
    monkeypatch.setattr(ingestion_graph, "monotonic", lambda: clock["value"])

    class SlowChunker:
        def split(self, documents):
            clock["value"] = 301.0
            return documents

    payload = {"source": str(source), "content_type": "text/plain", "requested_kind": "auto"}
    with pytest.raises(ValueError, match="INGESTION_TIMEOUT_SECONDS"):
        build_document_ingestion_graph(chunker=SlowChunker()).invoke(payload)

    clock["value"] = 0.0
    result = build_document_ingestion_graph(chunker=SlowChunker(), processing_timeout_seconds=1_800).invoke(payload)
    assert result["chunks"]


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf"), 7200.1])
def test_processing_timeout_rejects_unbounded_values(value: float) -> None:
    with pytest.raises(ValueError, match="document processing timeout"):
        build_document_ingestion_graph(processing_timeout_seconds=value)


def test_normalize_documents_removes_nulls_and_rejects_empty_extraction() -> None:
    normalized = _normalize_documents(
        [Document(page_content="\x00 kept text \x00", metadata={"source": "fixture"})],
        source="fallback",
        kind="text",
    )
    assert normalized[0].page_content == "kept text"
    assert normalized[0].metadata["loader"] == "text"

    pdf_metadata = _normalize_documents(
        [Document(page_content="page text", metadata={"page": 2, "source": "fixture.pdf"})],
        source="fallback.pdf",
        kind="pypdf",
    )
    assert pdf_metadata[0].metadata["page"] == 2
    assert isinstance(pdf_metadata[0].metadata["page"], int)

    with pytest.raises(ValueError, match="did not extract"):
        _normalize_documents([Document(page_content="\x00 \n", metadata={})], source="fixture", kind="text")
