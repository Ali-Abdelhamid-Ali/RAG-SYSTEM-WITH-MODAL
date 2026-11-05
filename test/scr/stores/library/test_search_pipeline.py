"""Retrieval-side library search: the read side of the index the library writes.

These tests moved here from ``test_pipeline.py`` when query-time search was split
out of ``scr/stores/library/pipeline.py`` into ``search_pipeline.py`` (the
``retrieval`` slice) on 2026-10-06.  Patch targets name ``search_pipeline``: the
search code reads ``monotonic``, ``sleep`` and ``log_metric`` from this module
now, so a patch on ``pipeline`` would no longer reach it -- and would fail,
because ``pipeline`` no longer imports those names.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from hashlib import sha256
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import warnings

import httpx
import pytest

from scr.stores.library.contracts import ClaimedIndexContext, LibraryConflict
from scr.stores.library.search_pipeline import (
    HybridFusionSettings,
    DenseQueryEmbedder,
    HybridLibrarySearchPipeline,
    HybridQueryEmbedder,
    LibrarySearchPipeline,
)
from scr.stores.library.qdrant import (
    LibraryDenseIndexReader,
    LibraryQdrantStore,
    LibrarySearchHit,
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_RECALL,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
    VECTOR_SIZE,
    library_hnsw_ef,
)
from scr.stores.library.hybrid_qdrant import (
    HYBRID_DENSE_VECTOR,
    HYBRID_SPARSE_VECTOR,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridRawSearchHit,
    LibraryHybridIndexReader,
    LibraryHybridQdrantStore,
)
from scr.stores.library.contracts import SearchLease
from scr.stores.library.management import LibrarySearchCandidate
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as _PINNED_BGE_REVISION

_STAMP = {"embedding_model": "bge-m3", "embedding_model_revision": _PINNED_BGE_REVISION}


def _context(*, scope: str = "private", source_kind: str = "file") -> ClaimedIndexContext:
    return ClaimedIndexContext(
        job_id=uuid4(), lease_fence=1, resource_id=uuid4(), version_id=uuid4(),
        scope=scope, owner_user_id="student@example.invalid" if scope == "private" else None,
        course_ref="program:medicine|level:2|semester:1|course:anatomy", chapter_ref="chapter:1",
        version_number=1, original_relative_path="private/a/b/source.txt",
        original_digest="", source_name="source.txt", source_media_type="text/plain",
        source_kind=source_kind, source_url="https://example.invalid/document" if source_kind == "url" else None,
        extracted_text=None, text_digest=None, extraction_manifest=None,
    )


class _Qdrant:
    """A read-port fake: search never provisions, writes or deletes."""

    def __init__(self) -> None:
        self.search_calls: list[dict] = []

    def search_authorized_version(self, **kwargs):
        self.search_calls.append(kwargs)
        return [LibrarySearchHit(id=uuid4(), score=0.8, payload={"version_id": str(kwargs["version_id"])})]


class _Embedder:
    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def embed_texts(self, texts):
        self.batches.append(list(texts))
        return [[0.25] * VECTOR_SIZE for _ in texts]


def test_search_embeds_once_and_uses_only_leased_scope_filters() -> None:
    qdrant, embedder = _Qdrant(), _Embedder()
    course_ref = _context().course_ref
    candidates = [
        LibrarySearchCandidate(
            resource_id=uuid4(), version_id=uuid4(), course_ref=course_ref,
            chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
        ),
        LibrarySearchCandidate(
            resource_id=uuid4(), version_id=uuid4(), course_ref=course_ref,
            chapter_ref="chapter:1", scope="public", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
        ),
    ]

    hits = LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search(
        query="question", candidates=candidates, owner_user_id="student@example.invalid", deadline_seconds=120,
    )

    assert len(hits) == 2
    assert embedder.batches == [["question"]]
    assert [call["collection_name"] for call in qdrant.search_calls] == [STUDENT_COLLECTION, UNIVERSITY_COLLECTION]
    assert qdrant.search_calls[0]["owner_user_id"] == "student@example.invalid"
    assert qdrant.search_calls[1]["owner_user_id"] is None
    assert all(1 <= call["timeout_seconds"] <= 120 for call in qdrant.search_calls)


def test_search_stage_metrics_expose_only_counts_and_safe_operation_fields(monkeypatch) -> None:
    import scr.stores.library.search_pipeline as search_pipeline_module

    qdrant, embedder = _Qdrant(), _Embedder()
    candidate = LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(search_pipeline_module, "log_metric", lambda event, **fields: events.append((event, fields)))

    LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search(
        query="secret prompt must never be a metric field",
        candidates=[candidate], owner_user_id="student@example.invalid", deadline_seconds=120,
    )

    assert [(event, fields["stage"]) for event, fields in events] == [
        ("stage_begin", "query_embedding"), ("stage_end", "query_embedding"),
        ("stage_begin", "qdrant_query"), ("stage_end", "qdrant_query"),
    ]
    assert all("secret prompt" not in repr(fields) and "student@example.invalid" not in repr(fields) for _, fields in events)


def test_search_execution_exposes_only_the_ephemeral_dense_vector_for_immediate_post_processing() -> None:
    qdrant, embedder = _Qdrant(), _Embedder()
    candidate = LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )

    execution = LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search_with_query_vector(
        query="question", candidates=[candidate], owner_user_id="student@example.invalid", deadline_seconds=120,
    )

    assert len(execution.hits) == 1
    assert execution.query_vector == tuple(0.25 for _ in range(VECTOR_SIZE))
    assert embedder.batches == [["question"]]


def test_search_fails_at_the_total_deadline_before_another_version_query(monkeypatch) -> None:
    qdrant, embedder = _Qdrant(), _Embedder()
    candidate = LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )
    moments = iter([0.0, 2.0])
    monkeypatch.setattr("scr.stores.library.search_pipeline.monotonic", lambda: next(moments))

    with pytest.raises(LibraryConflict, match="deadline exceeded"):
        LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search(
            query="question", candidates=[candidate], owner_user_id="student@example.invalid", deadline_seconds=1,
        )
    assert qdrant.search_calls == []


def test_search_does_not_start_a_qdrant_read_when_the_shared_deadline_expires_before_dispatch(monkeypatch) -> None:
    qdrant, embedder = _Qdrant(), _Embedder()
    candidate = LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )
    # start, after embedding, before Qdrant, then the retry helper checks the
    # deadline again immediately before dispatch.
    moments = iter([0.0, 0.0, 0.0, 2.0])
    monkeypatch.setattr("scr.stores.library.search_pipeline.monotonic", lambda: next(moments))

    with pytest.raises(LibraryConflict, match="deadline exceeded"):
        LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search(
            query="question", candidates=[candidate], owner_user_id="student@example.invalid", deadline_seconds=1,
        )
    assert qdrant.search_calls == []


def test_search_pipeline_closes_its_owned_provider_and_qdrant_transports() -> None:
    closed: list[str] = []

    class _ClosableQdrant:
        def close(self):
            closed.append("qdrant")

    class _ClosableEmbedder:
        def close(self):
            closed.append("embedder")

    LibrarySearchPipeline(qdrant=_ClosableQdrant(), embedder=_ClosableEmbedder()).close()

    assert sorted(closed) == ["embedder", "qdrant"]


def test_search_embedding_transport_reserves_time_for_bounded_qdrant_work(monkeypatch) -> None:
    from scr.stores.library.search_pipeline import build_library_search_embedding_http_client

    monkeypatch.delenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    client = build_library_search_embedding_http_client()
    try:
        assert client.timeout.read == 90
        assert client.timeout.connect == 10
    finally:
        client.close()

    monkeypatch.setenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", "111")
    with pytest.raises(RuntimeError, match="leave ten seconds"):
        build_library_search_embedding_http_client()

    monkeypatch.setenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", "50")
    local_client = build_library_search_embedding_http_client(deadline_seconds=60)
    try:
        assert local_client.timeout.read == 50
    finally:
        local_client.close()

    monkeypatch.setenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", "51")
    with pytest.raises(RuntimeError, match="leave ten seconds"):
        build_library_search_embedding_http_client(deadline_seconds=60)


def test_safe_qdrant_read_retries_only_transport_failures_inside_the_shared_deadline(monkeypatch) -> None:
    import scr.stores.library.search_pipeline as search_pipeline
    from qdrant_client.http.exceptions import ResponseHandlingException

    calls: list[int] = []
    pauses: list[float] = []

    def operation(timeout_seconds: int) -> list[object]:
        calls.append(timeout_seconds)
        if len(calls) == 1:
            raise ResponseHandlingException(OSError("temporary connection reset"))
        return ["verified-read"]

    monkeypatch.setattr(search_pipeline, "sleep", pauses.append)
    result = search_pipeline._safe_qdrant_read(
        operation,
        started=search_pipeline.monotonic(),
        deadline_seconds=10,
        timeout_cap_seconds=3,
        safe_retry_count=2,
        retry_backoff_seconds=0.2,
    )

    assert result == ["verified-read"]
    assert calls == [3, 3]
    assert pauses == [0.2]


def test_safe_qdrant_read_does_not_retry_library_contract_errors(monkeypatch) -> None:
    import scr.stores.library.search_pipeline as search_pipeline
    from scr.stores.library.qdrant import LibraryQdrantError

    calls = 0

    def operation(_timeout_seconds: int) -> list[object]:
        nonlocal calls
        calls += 1
        raise LibraryQdrantError("authorization response is invalid")

    monkeypatch.setattr(search_pipeline, "sleep", lambda _seconds: pytest.fail("unsafe error must not sleep/retry"))
    with pytest.raises(LibraryQdrantError, match="authorization"):
        search_pipeline._safe_qdrant_read(
            operation,
            started=search_pipeline.monotonic(),
            deadline_seconds=10,
            timeout_cap_seconds=3,
            safe_retry_count=2,
            retry_backoff_seconds=0.2,
        )
    assert calls == 1


def _hybrid_payload(candidate, *, owner_user_id: str | None, scope: str) -> dict[str, object]:
    text = "hybrid result"
    return {
        "resource_id": str(candidate.resource_id), "version_id": str(candidate.version_id),
        "text": text, "text_digest": sha256(text.encode()).hexdigest(), "extraction_manifest_digest": "a" * 64,
        "index_profile": "hybrid-v1", "embedding_model": "bge-m3-hybrid-v1",
        "embedding_model_revision": "5617a9f61b028005a4858fdac845db406aefb181",
        "scope": scope, "course_ref": candidate.course_ref, "chapter_ref": candidate.chapter_ref,
        "chunk_index": 0, "page": None, **({"owner_user_id": owner_user_id} if owner_user_id else {}),
    }


def test_dense_search_rejects_hybrid_candidates_before_embedding_or_qdrant_io():
    qdrant, embedder = _Qdrant(), _Embedder()
    candidate = LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1")
    with pytest.raises(LibraryConflict, match="non-dense"):
        LibrarySearchPipeline(qdrant=qdrant, embedder=embedder).search(query="question", candidates=[candidate], owner_user_id="student@example.invalid")
    assert embedder.batches == [] and qdrant.search_calls == []


def test_hybrid_search_batches_authorized_versions_by_scope_then_globally_fuses_raw_results():
    class _HybridEmbedder:
        def __init__(self): self.calls = []
        def embed_texts(self, texts, *, timeout_seconds):
            self.calls.append((list(texts), timeout_seconds))
            return [SimpleNamespace(dense=(0.1,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.2,))]
        def close(self): pass

    class _HybridQdrant:
        def __init__(self): self.calls = []
        def search_authorized_versions(self, **kwargs):
            self.calls.append(kwargs)
            scope = "private" if kwargs["collection_name"] == HYBRID_STUDENT_COLLECTION else "public"
            owner = kwargs["owner_user_id"]
            values = []
            for version_id, resource_id in kwargs["authorized_versions"].items():
                candidate = SimpleNamespace(version_id=version_id, resource_id=resource_id, course_ref=kwargs["course_ref"], chapter_ref=None)
                values.append(HybridRawSearchHit(version_id, 0.9 if kwargs["vector_name"] == HYBRID_DENSE_VECTOR else 0.6, _hybrid_payload(candidate, owner_user_id=owner, scope=scope), kwargs["collection_name"], kwargs["vector_name"]))
            return values
        def close(self): pass

    course = _context().course_ref
    candidates = [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="public", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
    ]
    store, embedder = _HybridQdrant(), _HybridEmbedder()
    execution = HybridLibrarySearchPipeline(qdrant=store, embedder=embedder).search_with_query_vectors(query="question", candidates=candidates, owner_user_id="student@example.invalid")

    assert embedder.calls == [(["question"], 110)]
    assert len(store.calls) == 4
    assert {(call["collection_name"], call["vector_name"]) for call in store.calls} == {(HYBRID_STUDENT_COLLECTION, HYBRID_DENSE_VECTOR), (HYBRID_STUDENT_COLLECTION, HYBRID_SPARSE_VECTOR), (HYBRID_UNIVERSITY_COLLECTION, HYBRID_DENSE_VECTOR), (HYBRID_UNIVERSITY_COLLECTION, HYBRID_SPARSE_VECTOR)}
    assert all(len(call["authorized_versions"]) == 1 for call in store.calls)
    assert len(execution.hits) == 2
    assert all(hit.dense_score == 0.9 and hit.sparse_score == 0.6 for hit in execution.hits)


def test_hybrid_search_rejects_mixed_profiles_before_provider_or_qdrant_io():
    class _HybridEmbedder:
        def __init__(self): self.called = False
        def embed_texts(self, *_args, **_kwargs): self.called = True; raise AssertionError("must not call")
        def close(self): pass
    class _HybridQdrant:
        def search_authorized_versions(self, **_kwargs): raise AssertionError("must not call")
        def close(self): pass
    course = _context().course_ref
    candidates = [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="dense-v1"),
    ]
    embedder = _HybridEmbedder()
    with pytest.raises(LibraryConflict, match="only hybrid"):
        HybridLibrarySearchPipeline(qdrant=_HybridQdrant(), embedder=embedder).search(query="question", candidates=candidates, owner_user_id="student@example.invalid")
    assert embedder.called is False


@pytest.fixture
def forbid_search_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """The search-profile tests below are driven by injected fakes only."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def _hybrid_profile_doubles():
    """Fakes that record the ``search_profile`` each Qdrant query was given."""

    class _HybridEmbedder:
        def embed_texts(self, texts, *, timeout_seconds):
            return [SimpleNamespace(dense=(0.1,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.2,)) for _ in texts]
        def close(self): pass

    class _HybridQdrant:
        def __init__(self): self.calls = []
        def search_authorized_versions(self, **kwargs):
            self.calls.append(kwargs)
            scope = "private" if kwargs["collection_name"] == HYBRID_STUDENT_COLLECTION else "public"
            owner = kwargs["owner_user_id"]
            hits = []
            for version_id, resource_id in kwargs["authorized_versions"].items():
                candidate = SimpleNamespace(version_id=version_id, resource_id=resource_id, course_ref=kwargs["course_ref"], chapter_ref=None)
                hits.append(HybridRawSearchHit(
                    version_id, 0.9 if kwargs["vector_name"] == HYBRID_DENSE_VECTOR else 0.6,
                    _hybrid_payload(candidate, owner_user_id=owner, scope=scope),
                    kwargs["collection_name"], kwargs["vector_name"],
                ))
            return hits
        def close(self): pass

    return _HybridQdrant(), _HybridEmbedder()


def _dense_candidate():
    return LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )


def _hybrid_candidates():
    course = _context().course_ref
    return [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="public", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
    ]


def test_student_facing_search_never_requests_the_recall_sweep(forbid_search_http) -> None:
    """The live path must not inherit the evaluation profile.

    ``compose_native_library_context`` hands the *same* pipeline pair to the
    student chat job runner and to the evaluation entrypoint, so the live
    default is the only thing standing between a student request and the wider
    ``recall`` sweep.  Both representations are checked: a regression that
    widened only the hybrid dense query would still slow every student search.
    """

    dense_qdrant, dense_embedder = _Qdrant(), _Embedder()
    LibrarySearchPipeline(qdrant=dense_qdrant, embedder=dense_embedder).search(
        query="question", candidates=[_dense_candidate()], owner_user_id="student@example.invalid",
    )
    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search(
        query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
    )

    assert [call["search_profile"] for call in dense_qdrant.search_calls] == [SEARCH_PROFILE_LIVE]
    dense_profiles = [call["search_profile"] for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_DENSE_VECTOR]
    assert dense_profiles == [SEARCH_PROFILE_LIVE, SEARCH_PROFILE_LIVE]
    assert SEARCH_PROFILE_RECALL not in {call.get("search_profile") for call in hybrid_qdrant.calls}


def test_evaluation_search_requests_the_recall_sweep_on_every_hnsw_backed_query(forbid_search_http) -> None:
    """The evaluation harness widens the sweep by naming the profile per call.

    Offline evaluation must not under-report recall because of a latency-tuned
    sweep, so it passes ``recall`` explicitly rather than relying on a
    construction-time default that the live caller would share.
    """

    dense_qdrant, dense_embedder = _Qdrant(), _Embedder()
    LibrarySearchPipeline(qdrant=dense_qdrant, embedder=dense_embedder).search(
        query="question", candidates=[_dense_candidate()], owner_user_id="student@example.invalid",
        search_profile=SEARCH_PROFILE_RECALL,
    )
    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search_with_query_vectors(
        query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
        search_profile=SEARCH_PROFILE_RECALL,
    )

    assert [call["search_profile"] for call in dense_qdrant.search_calls] == [SEARCH_PROFILE_RECALL]
    dense_calls = [call for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_DENSE_VECTOR]
    assert [call["search_profile"] for call in dense_calls] == [SEARCH_PROFILE_RECALL, SEARCH_PROFILE_RECALL]
    # The sparse representation is an inverted index with no HNSW graph, so no
    # sweep width is named for it at all -- the store resolves
    # ``search_params=None`` there whatever profile a caller asks for.
    sparse_calls = [call for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_SPARSE_VECTOR]
    assert sparse_calls and all("search_profile" not in call for call in sparse_calls)
    # The direction is the point: recall widens the sweep rather than trimming
    # it, because latency was not ef-bound at the measured scale.
    assert library_hnsw_ef(SEARCH_PROFILE_RECALL) > library_hnsw_ef(SEARCH_PROFILE_LIVE)


@pytest.mark.parametrize("profile", ["neighbor", "fastest-possible", ""])
def test_search_refuses_an_unknown_or_non_query_profile_before_embedding_or_qdrant_io(profile, forbid_search_http) -> None:
    """A bad profile is a refusal, never a paid embedding call.

    ``neighbor`` is rejected here on purpose: adjacent-chunk expansion is
    searched exactly and resolves its own profile inside the store, so it is
    not a sweep a query caller may select.
    """

    dense_qdrant, dense_embedder = _Qdrant(), _Embedder()
    with pytest.raises(LibraryConflict, match="search profile is invalid"):
        LibrarySearchPipeline(qdrant=dense_qdrant, embedder=dense_embedder).search(
            query="question", candidates=[_dense_candidate()], owner_user_id="student@example.invalid",
            search_profile=profile,
        )
    assert dense_embedder.batches == [] and dense_qdrant.search_calls == []

    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    with pytest.raises(LibraryConflict, match="search profile is invalid"):
        HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search(
            query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
            search_profile=profile,
        )
    assert hybrid_qdrant.calls == []


class _MixedQdrant(_Qdrant):
    def __init__(self, payloads) -> None:
        super().__init__()
        self._payloads = payloads

    def search_authorized_version(self, **kwargs):
        self.search_calls.append(kwargs)
        return [
            LibrarySearchHit(id=uuid4(), score=0.9 - index / 10, payload={"version_id": str(kwargs["version_id"]), **extra})
            for index, extra in enumerate(self._payloads)
        ]


def _candidate():
    return LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref=_context().course_ref,
        chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
    )


def test_search_reports_how_many_returned_points_still_need_a_reindex() -> None:
    qdrant = _MixedQdrant([dict(_STAMP), {}, {}])
    execution = LibrarySearchPipeline(qdrant=qdrant, embedder=_Embedder()).search_with_query_vector(
        query="question", candidates=[_candidate()], owner_user_id="student@example.invalid", deadline_seconds=120,
    )
    # Unstamped points are still served -- refusing them would refuse the corpus.
    assert len(execution.hits) == 3
    assert execution.unstamped_points == 2


def test_search_refuses_when_any_returned_point_came_from_another_model() -> None:
    qdrant = _MixedQdrant([dict(_STAMP), {"embedding_model": "bge-m3", "embedding_model_revision": "f" * 40}])
    with pytest.raises(LibraryConflict, match="provenance"):
        LibrarySearchPipeline(qdrant=qdrant, embedder=_Embedder()).search(
            query="question", candidates=[_candidate()], owner_user_id="student@example.invalid", deadline_seconds=120,
        )



# ---------------------------------------------------------------------------
# The writer owns the index; the reader sees it only through the read port.
# ---------------------------------------------------------------------------

_WRITE_OPERATIONS = frozenset({"provision", "upsert_verified", "delete_version"})


def _public_methods(owner: type) -> set[str]:
    return {name for name, value in vars(owner).items() if callable(value) and not name.startswith("_")}


@pytest.mark.parametrize(
    ("port", "store"),
    [(LibraryDenseIndexReader, LibraryQdrantStore), (LibraryHybridIndexReader, LibraryHybridQdrantStore)],
)
def test_the_published_read_port_is_the_stores_own_read_signatures_and_no_write(port, store) -> None:
    methods = _public_methods(port)
    assert methods and not (methods & _WRITE_OPERATIONS)
    # The concrete store still writes -- for the worker.  Only the port hides it.
    assert _WRITE_OPERATIONS <= _public_methods(store)
    for name in methods:
        assert inspect.signature(getattr(port, name)) == inspect.signature(getattr(store, name)), name


@pytest.mark.parametrize(
    ("port", "provider_path"),
    [
        (DenseQueryEmbedder, "scr.stores.embeddings.providers.ModalBGEEmbeddingProvider:ModalBGEEmbeddingProvider"),
        (HybridQueryEmbedder, "scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider:ModalBGEHybridEmbeddingProvider"),
    ],
)
def test_the_query_embedder_ports_are_the_gateway_clients_own_call_shapes(port, provider_path) -> None:
    import importlib

    module_name, class_name = provider_path.split(":")
    provider = getattr(importlib.import_module(module_name), class_name)

    def shape(function):
        return [(p.name, p.kind, p.default) for p in inspect.signature(function).parameters.values()]

    methods = _public_methods(port)
    assert methods == {"embed_texts", "validate_configuration", "close"}
    for name in methods:
        assert shape(getattr(port, name)) == shape(getattr(provider, name)), name


def test_search_reaches_the_index_only_through_read_port_operations() -> None:
    import scr.stores.library.search_pipeline as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    on_store = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr == "_qdrant"
    }
    assert on_store == {"verify_ready", "close", "search_authorized_version", "search_authorized_versions"}
    assert on_store <= _public_methods(LibraryDenseIndexReader) | _public_methods(LibraryHybridIndexReader)
    named = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not (named & _WRITE_OPERATIONS)


def test_the_library_never_imports_the_retrieval_slice() -> None:
    from test.inventory.non_rag_inventory import collect_import_edges

    edges = list(collect_import_edges())
    assert [
        f"{edge.path}:{edge.line} {edge.target_dotted}"
        for edge in edges
        if edge.source_module == "library" and edge.target_module == "retrieval"
    ] == []
    # Anti-vacuity: the reader -> writer edge this split relies on is seen.
    assert any(
        edge.path == "scr/stores/library/search_pipeline.py"
        and edge.target_dotted == "scr.stores.library.pipeline"
        and (edge.source_module, edge.target_module) == ("retrieval", "library")
        for edge in edges
    )


class _MemoryDenseStore(LibraryQdrantStore):
    # qdrant-client local mode does not persist payload indexes, so the index
    # schema check is skipped here exactly as in ``test_hybrid_qdrant.py``;
    # the schema itself is pinned against a mock in ``test_qdrant.py``.
    def _validate_indexes(self, *_args) -> None:
        return None


class _MemoryHybridStore(LibraryHybridQdrantStore):
    def _validate_indexes(self, *_args) -> None:
        return None


def _text_vector(text: str) -> list[float]:
    raw = [(byte / 255.0) - 0.5 for byte in sha256(text.encode("utf-8")).digest() * 32][:VECTOR_SIZE]
    norm = sum(value * value for value in raw) ** 0.5
    return [value / norm for value in raw]


class _TextEmbedder:
    def embed_texts(self, texts):
        return [_text_vector(text) for text in texts]

    def validate_configuration(self) -> None:
        pass

    def close(self) -> None:
        pass


class _TextHybridEmbedder(_TextEmbedder):
    def embed_texts(self, texts, *, timeout_seconds=120):
        embeddings = []
        for text in texts:
            terms = sorted({int(sha256(word.encode()).hexdigest(), 16) % 5000 for word in text.lower().split()})
            embeddings.append(SimpleNamespace(
                dense=tuple(_text_vector(text)), sparse_indices=tuple(terms),
                sparse_values=tuple(1.0 / (1 + rank) for rank in range(len(terms))),
            ))
        return embeddings


_CORPUS = (
    "the optic nerve carries visual signals", "retina photoreceptors rods and cones",
    "glaucoma raises intraocular pressure", "cornea refracts incoming light",
    "lens accommodation for near vision", "macula central high acuity vision",
)


def test_a_query_over_what_the_library_wrote_returns_exactly_what_the_read_port_returns() -> None:
    """Round trip on a real local Qdrant: library writes, retrieval reads.

    The search pipeline adds bounded orchestration (one embedding, the scope to
    collection mapping, the shared deadline, global ordering) and nothing else,
    so its hits must be the store read port's own hits in that order.  The
    collections the worker created are the only ones that exist afterwards.
    """

    from qdrant_client import QdrantClient

    from scr.stores.library.hybrid_qdrant import fuse_global_rrf
    from scr.stores.library.pipeline import LibraryExtractedChunk, LibraryIndexPipeline
    from scr.stores.library.search_pipeline import HybridLibraryPipelineReadiness, LibraryPipelineReadiness

    def context(scope: str, profile: str) -> ClaimedIndexContext:
        return replace(_context(scope=scope), index_profile=profile)

    def candidate(item: ClaimedIndexContext) -> LibrarySearchCandidate:
        return LibrarySearchCandidate(
            resource_id=item.resource_id, version_id=item.version_id, course_ref=item.course_ref,
            chapter_ref=item.chapter_ref, scope=item.scope,
            lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile=item.index_profile,
        )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # local mode: "Payload indexes have no effect"
        client = QdrantClient(":memory:")
        dense_store, hybrid_store = _MemoryDenseStore(client=client), _MemoryHybridStore(client=client)
        writer = LibraryIndexPipeline(
            originals=SimpleNamespace(), qdrant=dense_store, embedder=_TextEmbedder(),
            hybrid_qdrant=hybrid_store, hybrid_embedder=_TextHybridEmbedder(),
        )
        written = [context("private", "dense-v1"), context("public", "dense-v1"),
                   context("private", "hybrid-v1"), context("public", "hybrid-v1")]
        for offset, item in enumerate(written):
            texts = _CORPUS[offset:offset + 3]
            chunks = [LibraryExtractedChunk(index=i, text=text, page=1) for i, text in enumerate(texts)]
            manifest = json.dumps({"format": "library-extraction-v2", "chunks": [
                {"index": chunk.index, "page": 1, "text": chunk.text} for chunk in chunks
            ]})
            writer.index(context=item, chunks=chunks, extraction_manifest=manifest)
    created = sorted(item.name for item in client.get_collections().collections)
    owner = "student@example.invalid"
    query = "optic nerve vision pressure"

    dense = LibrarySearchPipeline(qdrant=dense_store, embedder=_TextEmbedder()).search_with_query_vector(
        query=query, candidates=[candidate(written[0]), candidate(written[1])], owner_user_id=owner, limit=4,
    )
    direct = [
        *dense_store.search_authorized_version(
            collection_name=STUDENT_COLLECTION, version_id=written[0].version_id, course_ref=written[0].course_ref,
            owner_user_id=owner, query_vector=tuple(_text_vector(query)), limit=8,
        ),
        *dense_store.search_authorized_version(
            collection_name=UNIVERSITY_COLLECTION, version_id=written[1].version_id, course_ref=written[1].course_ref,
            query_vector=tuple(_text_vector(query)), limit=8,
        ),
    ]
    assert len(direct) == 6
    # qdrant-client local mode scores in float32, so the same query can differ
    # in the last bits between two calls (0.0371333051 vs 0.0371333099 was
    # observed); compare everything else exactly and the scores approximately.
    def dense_shape(hits):
        return [(hit.id, hit.collection_name, dict(hit.payload)) for hit in hits]

    expected_dense = sorted(direct, key=lambda hit: (-hit.score, str(hit.id)))[:4]
    assert dense_shape(dense.hits) == dense_shape(expected_dense)
    assert [hit.score for hit in dense.hits] == pytest.approx([hit.score for hit in expected_dense], abs=1e-6)
    assert dense.query_vector == tuple(_text_vector(query))
    assert dense.unstamped_points == 0  # the writer stamped every point it wrote

    hybrid_candidates = [candidate(written[2]), candidate(written[3])]
    hybrid = HybridLibrarySearchPipeline(qdrant=hybrid_store, embedder=_TextHybridEmbedder(),
        # Pinned: these rankings were recorded with the equal-vote RRF.
        fusion=HybridFusionSettings(fusion="rrf")).search_with_query_vectors(
        query=query, candidates=hybrid_candidates, owner_user_id=owner, limit=4,
    )
    (embedding,) = _TextHybridEmbedder().embed_texts([query])
    raw: dict[str, list] = {HYBRID_DENSE_VECTOR: [], HYBRID_SPARSE_VECTOR: []}
    for item, collection, scoped_owner in (
        (written[2], HYBRID_STUDENT_COLLECTION, owner), (written[3], HYBRID_UNIVERSITY_COLLECTION, None),
    ):
        for vector_name in raw:
            raw[vector_name].extend(hybrid_store.search_authorized_versions(
                collection_name=collection, vector_name=vector_name,
                authorized_versions={item.version_id: item.resource_id}, course_ref=item.course_ref,
                owner_user_id=scoped_owner, limit=8,
                **({"dense_query": embedding.dense} if vector_name == HYBRID_DENSE_VECTOR else {
                    "sparse_indices": embedding.sparse_indices, "sparse_values": embedding.sparse_values}),
            ))
    assert raw[HYBRID_DENSE_VECTOR] and raw[HYBRID_SPARSE_VECTOR]
    expected = fuse_global_rrf(dense_hits=raw[HYBRID_DENSE_VECTOR], sparse_hits=raw[HYBRID_SPARSE_VECTOR], limit=4, k=2)
    assert len(expected) == 4

    def hybrid_shape(hits):
        return [(hit.id, hit.collection_name, dict(hit.payload), hit.fused_rank_score) for hit in hits]

    assert hybrid_shape(hybrid.fused_hits) == hybrid_shape(expected)
    for got, want in zip(hybrid.fused_hits, expected, strict=True):
        for field in ("dense_score", "sparse_score"):
            assert (getattr(got, field) is None) == (getattr(want, field) is None)
            if getattr(want, field) is not None:
                assert getattr(got, field) == pytest.approx(getattr(want, field), abs=1e-6)

    # Reading changed nothing, and the API readiness probe never provisions:
    # on an empty Qdrant it refuses instead of creating a collection.
    assert sorted(item.name for item in client.get_collections().collections) == created
    empty = QdrantClient(":memory:")
    with pytest.raises(Exception, match="not provisioned"):
        LibraryPipelineReadiness(qdrant=_MemoryDenseStore(client=empty), embedder=_TextEmbedder()).check_ready()
    with pytest.raises(Exception, match="not provisioned"):
        HybridLibraryPipelineReadiness(qdrant=_MemoryHybridStore(client=empty), embedder=_TextHybridEmbedder()).check_ready()
    assert empty.get_collections().collections == []


# ---------------------------------------------------------------------------
# Search equivalence across the split, pinned (2026-10-11).
#
# The expected rankings below were derived by running exactly this code against
# the pre-split tree (``pipeline.LibrarySearchPipeline`` /
# ``pipeline.HybridLibrarySearchPipeline``, from the pre-change copies archived
# in ``.cache/deleted-archive-20261005/libret-cycle-pass-20261006/pre-change/``)
# and against the split tree; both produced these values (scores rounded to six
# decimals), which are now pinned.
# Every input is deterministic: fixed UUIDs (so ``deterministic_point_id`` is
# fixed), a hash-derived embedder and a local in-memory Qdrant.


def _pinned_context(name: str, *, scope: str, profile: str) -> ClaimedIndexContext:
    from uuid import NAMESPACE_URL, uuid5

    return ClaimedIndexContext(
        job_id=uuid5(NAMESPACE_URL, f"job:{name}"), lease_fence=1,
        resource_id=uuid5(NAMESPACE_URL, f"resource:{name}"), version_id=uuid5(NAMESPACE_URL, f"version:{name}"),
        scope=scope, owner_user_id="student@example.invalid" if scope == "private" else None,
        course_ref="program:medicine|level:2|semester:1|course:anatomy", chapter_ref="chapter:1",
        version_number=1, original_relative_path="private/a/b/source.txt",
        original_digest="", source_name="source.txt", source_media_type="text/plain",
        source_kind="file", source_url=None, extracted_text=None, text_digest=None,
        extraction_manifest=None, index_profile=profile,
    )


_PINNED_QUERIES = ("optic nerve vision pressure", "cornea lens light", "retina rods cones macula")


def _pinned_rankings() -> dict[str, list[list[object]]]:
    from uuid import NAMESPACE_URL, uuid5

    from qdrant_client import QdrantClient

    from scr.stores.library.pipeline import LibraryExtractedChunk, LibraryIndexPipeline
    from scr.stores.library.search_pipeline import HybridLibrarySearchPipeline, LibrarySearchPipeline

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # local mode: "Payload indexes have no effect"
        client = QdrantClient(":memory:")
        dense_store, hybrid_store = _MemoryDenseStore(client=client), _MemoryHybridStore(client=client)
        writer = LibraryIndexPipeline(
            originals=SimpleNamespace(), qdrant=dense_store, embedder=_TextEmbedder(),
            hybrid_qdrant=hybrid_store, hybrid_embedder=_TextHybridEmbedder(),
        )
        written = [
            _pinned_context(name, scope=scope, profile=profile)
            for name, scope, profile in (
                ("dense-private", "private", "dense-v1"), ("dense-public", "public", "dense-v1"),
                ("hybrid-private", "private", "hybrid-v1"), ("hybrid-public", "public", "hybrid-v1"),
            )
        ]
        for offset, item in enumerate(written):
            texts = _CORPUS[offset:offset + 3]
            chunks = [LibraryExtractedChunk(index=i, text=text, page=1) for i, text in enumerate(texts)]
            manifest = json.dumps({"format": "library-extraction-v2", "chunks": [
                {"index": chunk.index, "page": 1, "text": chunk.text} for chunk in chunks
            ]})
            writer.index(context=item, chunks=chunks, extraction_manifest=manifest)

    def candidate(item: ClaimedIndexContext) -> LibrarySearchCandidate:
        lease = SearchLease(uuid5(NAMESPACE_URL, f"lease:{item.version_id}"), item.resource_id, item.version_id, "holder")
        return LibrarySearchCandidate(
            resource_id=item.resource_id, version_id=item.version_id, course_ref=item.course_ref,
            chapter_ref=item.chapter_ref, scope=item.scope, lease=lease, index_profile=item.index_profile,
        )

    owner = "student@example.invalid"
    dense = LibrarySearchPipeline(qdrant=dense_store, embedder=_TextEmbedder())
    hybrid = HybridLibrarySearchPipeline(qdrant=hybrid_store, embedder=_TextHybridEmbedder(),
        # Pinned: these rankings were recorded with the equal-vote RRF.
        fusion=HybridFusionSettings(fusion="rrf"))
    rankings: dict[str, list[list[object]]] = {}
    for query in _PINNED_QUERIES:
        for profile in (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL):
            dense_hits = dense.search(
                query=query, candidates=[candidate(written[0]), candidate(written[1])],
                owner_user_id=owner, limit=4, search_profile=profile,
            )
            rankings[f"dense|{profile}|{query}"] = [
                [str(hit.id), hit.collection_name, hit.payload["chunk_index"], hit.score] for hit in dense_hits
            ]
            fused = hybrid.search_with_query_vectors(
                query=query, candidates=[candidate(written[2]), candidate(written[3])],
                owner_user_id=owner, limit=4, search_profile=profile,
            ).fused_hits
            rankings[f"hybrid|{profile}|{query}"] = [
                [
                    str(hit.id), hit.collection_name, hit.payload["chunk_index"],
                    hit.dense_score, hit.sparse_score, hit.fused_rank_score,
                ]
                for hit in fused
            ]
    return rankings



_PINNED_EXPECTED: dict[str, list[list[object]]] = {
    'dense|live|cornea lens light': [
        ['27803ab6-6261-5b5c-a83c-8eaf521853d3', 'university_materials', 2, 0.307393],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, 0.220806],
        ['0cc4a22e-7a28-5393-88dd-b6f01c643fd9', 'student_materials', 2, 0.048656],
        ['1ff443ef-e80c-532c-8014-566be7953674', 'university_materials', 1, 0.048656],
    ],
    'dense|live|optic nerve vision pressure': [
        ['22412f7b-e8e0-51b2-8f48-df90720dceb3', 'student_materials', 1, 0.037133],
        ['d10e6bff-0b73-57c3-988c-f04575c42e12', 'university_materials', 0, 0.037133],
        ['27803ab6-6261-5b5c-a83c-8eaf521853d3', 'university_materials', 2, -0.168367],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, -0.188079],
    ],
    'dense|live|retina rods cones macula': [
        ['22412f7b-e8e0-51b2-8f48-df90720dceb3', 'student_materials', 1, 0.266207],
        ['d10e6bff-0b73-57c3-988c-f04575c42e12', 'university_materials', 0, 0.266207],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, -0.062612],
        ['0cc4a22e-7a28-5393-88dd-b6f01c643fd9', 'student_materials', 2, -0.139455],
    ],
    'dense|recall|cornea lens light': [
        ['27803ab6-6261-5b5c-a83c-8eaf521853d3', 'university_materials', 2, 0.307393],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, 0.220806],
        ['0cc4a22e-7a28-5393-88dd-b6f01c643fd9', 'student_materials', 2, 0.048656],
        ['1ff443ef-e80c-532c-8014-566be7953674', 'university_materials', 1, 0.048656],
    ],
    'dense|recall|optic nerve vision pressure': [
        ['22412f7b-e8e0-51b2-8f48-df90720dceb3', 'student_materials', 1, 0.037133],
        ['d10e6bff-0b73-57c3-988c-f04575c42e12', 'university_materials', 0, 0.037133],
        ['27803ab6-6261-5b5c-a83c-8eaf521853d3', 'university_materials', 2, -0.168367],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, -0.188079],
    ],
    'dense|recall|retina rods cones macula': [
        ['22412f7b-e8e0-51b2-8f48-df90720dceb3', 'student_materials', 1, 0.266207],
        ['d10e6bff-0b73-57c3-988c-f04575c42e12', 'university_materials', 0, 0.266207],
        ['8468e065-6331-5cd0-9847-ba7897315288', 'student_materials', 0, -0.062612],
        ['0cc4a22e-7a28-5393-88dd-b6f01c643fd9', 'student_materials', 2, -0.139455],
    ],
    'hybrid|live|cornea lens light': [
        ['af1cea82-f7cc-5551-bd2a-74766ebea81a', 'student_materials_hybrid_v1', 1, 0.307393, 1.25, 1.0],
        ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0', 'university_materials_hybrid_v1', 0, 0.307393, 1.25, 0.666667],
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, -0.108922, 0.333333, 0.416667],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, -0.108922, 0.333333, 0.342857],
    ],
    'hybrid|live|optic nerve vision pressure': [
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, 0.056894, 0.05, 0.833333],
        ['4f7a221d-e72c-5c27-b188-7ea5b240a641', 'student_materials_hybrid_v1', 0, -0.215553, 0.125, 0.642857],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, 0.056894, 0.05, 0.583333],
        ['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52', 'university_materials_hybrid_v1', 2, -0.118168, 0.05, 0.45],
    ],
    'hybrid|live|retina rods cones macula': [
        ['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52', 'university_materials_hybrid_v1', 2, 0.011331, 0.166667, 1.0],
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, -0.129712, None, 0.333333],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, -0.129712, None, 0.25],
        ['4f7a221d-e72c-5c27-b188-7ea5b240a641', 'student_materials_hybrid_v1', 0, -0.139455, None, 0.2],
    ],
    'hybrid|recall|cornea lens light': [
        ['af1cea82-f7cc-5551-bd2a-74766ebea81a', 'student_materials_hybrid_v1', 1, 0.307393, 1.25, 1.0],
        ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0', 'university_materials_hybrid_v1', 0, 0.307393, 1.25, 0.666667],
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, -0.108922, 0.333333, 0.416667],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, -0.108922, 0.333333, 0.342857],
    ],
    'hybrid|recall|optic nerve vision pressure': [
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, 0.056894, 0.05, 0.833333],
        ['4f7a221d-e72c-5c27-b188-7ea5b240a641', 'student_materials_hybrid_v1', 0, -0.215553, 0.125, 0.642857],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, 0.056894, 0.05, 0.583333],
        ['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52', 'university_materials_hybrid_v1', 2, -0.118168, 0.05, 0.45],
    ],
    'hybrid|recall|retina rods cones macula': [
        ['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52', 'university_materials_hybrid_v1', 2, 0.011331, 0.166667, 1.0],
        ['8250f251-dda9-5092-baf2-fd9dc6173e8b', 'student_materials_hybrid_v1', 2, -0.129712, None, 0.333333],
        ['210ed6a5-7453-5bd0-85fc-fe1604a67664', 'university_materials_hybrid_v1', 1, -0.129712, None, 0.25],
        ['4f7a221d-e72c-5c27-b188-7ea5b240a641', 'student_materials_hybrid_v1', 0, -0.139455, None, 0.2],
    ],
}


def test_search_returns_the_pre_split_rankings_for_fixed_queries() -> None:
    """The split moved search code; it must not have moved a single result.

    Dense and hybrid, live and recall, three queries each: every ranked
    id, collection, chunk index and score equals what the pre-split
    pipeline search produced on the same index.
    """

    actual = _pinned_rankings()
    assert sorted(actual) == sorted(_PINNED_EXPECTED)
    for key, expected_rows in _PINNED_EXPECTED.items():
        rows = actual[key]
        # ids, collections and chunk indexes exactly; scores to 1e-6, because
        # qdrant-client local mode scores in float32 and the last bits of the
        # same query's score can differ between calls.
        assert [row[:3] for row in rows] == [row[:3] for row in expected_rows], key
        for row, expected_row in zip(rows, expected_rows, strict=True):
            for value, expected_value in zip(row[3:], expected_row[3:], strict=True):
                assert (value is None) == (expected_value is None), key
                if expected_value is not None:
                    assert value == pytest.approx(expected_value, abs=1e-6), key
