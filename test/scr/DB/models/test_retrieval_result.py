"""Mirrors schema-only retrieval telemetry; runtime RAG remains excluded."""
from scr.DB.models.retrieval_result import RetrievalResult


def test_retrieval_result_columns_are_inventory_only_in_non_rag_suite() -> None:
    assert {
        "retrieval_request_id", "provider", "collection_name", "chunk_id", "selected_rank",
        "vector_score", "sparse_score", "fused_rank_score", "score_basis", "collection_policy_version",
    } <= set(RetrievalResult.__table__.c.keys())
    assert RetrievalResult.__table__.c.vector_score.nullable is True
    assert RetrievalResult.__table__.c.sparse_score.nullable is True
    assert RetrievalResult.__table__.c.fused_rank_score.nullable is True
    assert RetrievalResult.__table__.c.document_id.type.__class__.__name__ == "Text"
