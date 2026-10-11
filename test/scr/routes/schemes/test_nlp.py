"""``scr/routes/schemes/nlp.py``: the retrieval-only library-search contract."""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.routes.schemes.nlp import LibrarySearchHitResponse, LibrarySearchRequest, LibrarySearchResponse


def test_search_request_takes_no_identity_or_history_from_the_client() -> None:
    accepted = LibrarySearchRequest.model_validate({"course_ref": "c-1", "query": "q"})
    assert (accepted.chapter_refs, accepted.private_resource_ids, accepted.limit) == ([], [], 20)
    for extra in ("owner_user_id", "user_id", "history", "site"):
        with pytest.raises(ValidationError):
            LibrarySearchRequest.model_validate({"course_ref": "c-1", "query": "q", extra: "x"})


@pytest.mark.parametrize(
    "override",
    [
        {"course_ref": ""},
        {"query": ""},
        {"query": "q" * 2_001},
        {"limit": 0},
        {"limit": 51},
        {"chapter_refs": [f"ch-{index}" for index in range(51)]},
        {"private_resource_ids": ["not-a-uuid"]},
    ],
)
def test_search_request_bounds_are_enforced_at_validation(override: dict) -> None:
    with pytest.raises(ValidationError):
        LibrarySearchRequest.model_validate({"course_ref": "c-1", "query": "q", **override})


def test_search_hit_keeps_dense_score_nullable_and_the_score_basis_closed() -> None:
    hit = {
        "resource_id": str(uuid4()),
        "version_id": str(uuid4()),
        "score": None,
        "score_basis": "rrf-v1",
        "collection_policy_version": "hybrid-v1",
        "collection_name": "synthetic",
        "chunk_index": 0,
        "text": "t",
    }
    parsed = LibrarySearchHitResponse.model_validate(hit)
    assert (parsed.score, parsed.sparse_score, parsed.fused_rank_score, parsed.page) == (None, None, None, None)
    with pytest.raises(ValidationError):
        LibrarySearchHitResponse.model_validate({**hit, "score_basis": "rrf-score"})
    with pytest.raises(ValidationError):
        LibrarySearchHitResponse.model_validate({**hit, "collection_policy_version": "qdrant-v2"})
    assert LibrarySearchResponse().items == []
