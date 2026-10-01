"""Mirrors schema-only retrieval telemetry; runtime RAG remains excluded."""
from scr.DB.models.retrieval_result import RetrievalResult


def test_retrieval_result_columns_are_inventory_only_in_non_rag_suite() -> None:
    assert {"retrieval_request_id", "provider", "collection_name", "chunk_id", "selected_rank"} <= set(RetrievalResult.__table__.c.keys())
