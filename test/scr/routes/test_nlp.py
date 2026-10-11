"""Retrieval-only library search route: scoped actor, leases, no MedMo generation."""

from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from scr.integrations.library_api import ResolvedLibraryActor
from scr.routes import nlp
from scr.stores.library.contracts import LibraryActor, SearchLease
from scr.stores.library.hybrid_qdrant import HYBRID_UNIVERSITY_COLLECTION, HybridFusedSearchHit
from scr.stores.library.qdrant import UNIVERSITY_COLLECTION
from scr.stores.library.management import LibrarySearchCandidate


def test_library_search_uses_actor_authorized_leases_then_releases_every_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, lease_id, hit_id = uuid4(), uuid4(), uuid4(), uuid4()
    candidate = LibrarySearchCandidate(
        resource_id=resource_id,
        version_id=version_id,
        course_ref="course/hash",
        chapter_ref="chapter/cells",
        scope="public",
        lease=SearchLease(lease_id, resource_id, version_id, "holder"),
    )
    calls: list[tuple[str, dict]] = []

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def acquire_search_candidates(self, **kwargs):
            calls.append(("acquire", kwargs))
            return [candidate]

        def release_search_candidate(self, **kwargs):
            calls.append(("release", kwargs))

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime
            self.management = _Management()

    class _Pipeline:
        def search(self, **kwargs):
            calls.append(("search", kwargs))
            return [SimpleNamespace(
                id=hit_id,
                score=0.9,
                collection_name=UNIVERSITY_COLLECTION,
                payload={
                    "resource_id": str(resource_id), "version_id": str(version_id),
                    "course_ref": "course/hash", "chapter_ref": "chapter/cells",
                    "scope": "public", "text": "authorized course chunk",
                    "text_digest": sha256(b"authorized course chunk").hexdigest(),
                    "chunk_index": 2, "page": 3,
                },
            )]

    app.state.rag_library_search_pipeline = _Pipeline()
    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    monkeypatch.setattr(nlp, "LibraryApiService", _LibraryService)
    app.include_router(nlp.router, prefix="/v1")

    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={
            "course_ref": "course/hash", "query": "What is a cell?",
            "chapter_refs": ["chapter/cells"], "limit": 1,
        })

    assert response.status_code == 200
    assert response.json() == {"items": [{
        "resource_id": str(resource_id), "version_id": str(version_id),
        "score": 0.9, "sparse_score": None, "fused_rank_score": None,
        "score_basis": "raw_dense_cosine", "collection_policy_version": "qdrant-v1",
        "collection_name": UNIVERSITY_COLLECTION, "chunk_index": 2, "page": 3,
        "text": "authorized course chunk",
    }]}
    acquired = dict(calls[0][1])
    assert acquired["actor"] == actor
    assert acquired["course_ref"] == "course/hash"
    assert calls[1][0] == "search"
    assert calls[2][0] == "release"
    assert calls[2][1]["lease_id"] == lease_id


def test_library_search_keeps_successful_response_when_lease_release_fails_and_reports_safe_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, lease_id, hit_id = uuid4(), uuid4(), uuid4(), uuid4()
    candidate = LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/hash",
        chapter_ref="chapter/cells", scope="public",
        lease=SearchLease(lease_id, resource_id, version_id, "holder"),
    )
    reported: list[tuple[str, dict[str, object], str | None]] = []

    class _Timer:
        @classmethod
        def begin(cls, stage: str, **fields: object) -> "_Timer":
            reported.append((stage, fields, None))
            return cls()

        def fail(self, error: BaseException | None = None) -> None:
            stage, fields, _ = reported[-1]
            reported[-1] = (stage, fields, type(error).__name__ if error is not None else None)

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def acquire_search_candidates(self, **_kwargs):
            return [candidate]

        def release_search_candidate(self, **_kwargs):
            raise RuntimeError("query=private study material")

    class _LibraryService:
        def __init__(self, _runtime):
            self.management = _Management()

    class _Pipeline:
        def search(self, **_kwargs):
            text = "authorized course chunk"
            return [SimpleNamespace(
                id=hit_id, score=0.9, collection_name=UNIVERSITY_COLLECTION,
                payload={
                    "resource_id": str(resource_id), "version_id": str(version_id),
                    "course_ref": "course/hash", "chapter_ref": "chapter/cells", "scope": "public",
                    "text": text, "text_digest": sha256(text.encode()).hexdigest(),
                    "chunk_index": 0, "page": 0,
                },
            )]

    app.state.rag_library_search_pipeline = _Pipeline()
    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    monkeypatch.setattr(nlp, "LibraryApiService", _LibraryService)
    monkeypatch.setattr(nlp, "SafeStageTimer", _Timer)
    app.include_router(nlp.router, prefix="/v1")

    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={"course_ref": "course/hash", "query": "cells"})

    assert response.status_code == 200
    assert reported == [("sql_transaction_scope", {"count": 1}, "RuntimeError")]


def test_library_search_fails_closed_without_the_isolated_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    app.include_router(nlp.router, prefix="/v1")
    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={"course_ref": "course/hash", "query": "cells"})

    assert response.status_code == 503


def test_library_search_serializes_hybrid_sparse_only_rank_without_faking_dense_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, lease_id, hit_id = uuid4(), uuid4(), uuid4(), uuid4()
    candidate = LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/hash",
        chapter_ref=None, scope="public",
        lease=SearchLease(lease_id, resource_id, version_id, "holder"),
        index_profile="hybrid-v1",
    )

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def acquire_search_candidates(self, **_kwargs):
            return [candidate]

        def release_search_candidate(self, **_kwargs):
            return None

    class _LibraryService:
        def __init__(self, _runtime):
            self.management = _Management()

    class _Pipeline:
        def search(self, **_kwargs):
            return [HybridFusedSearchHit(
                id=hit_id, collection_name=HYBRID_UNIVERSITY_COLLECTION,
                dense_score=None, sparse_score=0.23, fused_rank_score=0.5,
                payload={
                    "resource_id": str(resource_id), "version_id": str(version_id),
                    "course_ref": "course/hash", "chapter_ref": None, "scope": "public",
                    "text": "authorized sparse chunk",
                    "text_digest": sha256(b"authorized sparse chunk").hexdigest(),
                    "chunk_index": 1, "page": 0, "index_profile": "hybrid-v1",
                },
            )]

    app.state.rag_library_search_pipeline = _Pipeline()
    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    monkeypatch.setattr(nlp, "LibraryApiService", _LibraryService)
    app.include_router(nlp.router, prefix="/v1")

    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={"course_ref": "course/hash", "query": "sparse"})

    assert response.status_code == 200
    assert response.json() == {"items": [{
        "resource_id": str(resource_id), "version_id": str(version_id),
        "score": None, "sparse_score": 0.23, "fused_rank_score": 0.5,
        "score_basis": "rrf-v1", "collection_policy_version": "hybrid-v1",
        "collection_name": HYBRID_UNIVERSITY_COLLECTION,
        "chunk_index": 1, "page": 0, "text": "authorized sparse chunk",
    }]}


def test_library_search_rejects_hybrid_rrf_as_a_dense_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, lease_id, hit_id = uuid4(), uuid4(), uuid4(), uuid4()
    candidate = LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/hash",
        chapter_ref=None, scope="public",
        lease=SearchLease(lease_id, resource_id, version_id, "holder"),
        index_profile="hybrid-v1",
    )

    async def resolve(_request: Request, *, purpose):
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def acquire_search_candidates(self, **_kwargs): return [candidate]
        def release_search_candidate(self, **_kwargs): return None

    class _LibraryService:
        def __init__(self, _runtime): self.management = _Management()

    class _Pipeline:
        def search(self, **_kwargs):
            return [HybridFusedSearchHit(
                id=hit_id, collection_name=HYBRID_UNIVERSITY_COLLECTION,
                dense_score=0.1, sparse_score=0.2, fused_rank_score=1.1,
                payload={
                    "resource_id": str(resource_id), "version_id": str(version_id),
                    "course_ref": "course/hash", "chapter_ref": None, "scope": "public",
                    "text": "invalid rank", "text_digest": sha256(b"invalid rank").hexdigest(),
                    "chunk_index": 0, "index_profile": "hybrid-v1",
                },
            )]

    app.state.rag_library_search_pipeline = _Pipeline()
    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    monkeypatch.setattr(nlp, "LibraryApiService", _LibraryService)
    app.include_router(nlp.router, prefix="/v1")
    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={"course_ref": "course/hash", "query": "rank"})
    assert response.status_code == 503


def test_library_search_rejects_private_payload_owned_by_another_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, lease_id, hit_id = uuid4(), uuid4(), uuid4(), uuid4()
    candidate = LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/hash", chapter_ref=None,
        scope="private", lease=SearchLease(lease_id, resource_id, version_id, "holder"),
    )

    async def resolve(_request: Request, *, purpose):
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def acquire_search_candidates(self, **_kwargs): return [candidate]
        def release_search_candidate(self, **_kwargs): return None

    class _LibraryService:
        def __init__(self, _runtime): self.management = _Management()

    class _Pipeline:
        def search(self, **_kwargs):
            text = "foreign owner chunk"
            return [SimpleNamespace(
                id=hit_id, score=0.2, collection_name="student_materials",
                payload={
                    "resource_id": str(resource_id), "version_id": str(version_id),
                    "course_ref": "course/hash", "chapter_ref": None, "scope": "private",
                    "owner_user_id": "other@example.invalid", "text": text,
                    "text_digest": sha256(text.encode()).hexdigest(), "chunk_index": 0, "page": None,
                },
            )]

    app.state.rag_library_search_pipeline = _Pipeline()
    monkeypatch.setattr(nlp, "resolve_library_actor", resolve)
    monkeypatch.setattr(nlp, "LibraryApiService", _LibraryService)
    app.include_router(nlp.router, prefix="/v1")
    with TestClient(app) as client:
        response = client.post("/v1/nlp/search", json={"course_ref": "course/hash", "query": "foreign"})
    assert response.status_code == 503
