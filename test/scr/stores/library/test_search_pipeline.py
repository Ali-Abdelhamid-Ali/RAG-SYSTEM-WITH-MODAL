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
    HybridLibrarySearchPipeline,
    HybridQueryEmbedder,
)
from scr.stores.library.qdrant import (
    LibraryQdrantSettings,
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_RECALL,
    VECTOR_SIZE,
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


def test_hybrid_search_spans_several_authorized_courses_in_one_global_fusion():
    """A multi-course selection (served by the dense-v1 path before D1) is
    searched course by course, each query fenced to its own course, and the
    raw rankings are fused once."""

    class _HybridEmbedder:
        def __init__(self): self.calls = 0
        def embed_texts(self, texts, *, timeout_seconds):
            self.calls += 1
            return [SimpleNamespace(dense=(0.1,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.2,))]
        def close(self): pass

    class _HybridQdrant:
        def __init__(self): self.calls = []
        def search_authorized_versions(self, **kwargs):
            self.calls.append(kwargs)
            scope = "private" if kwargs["collection_name"] == HYBRID_STUDENT_COLLECTION else "public"
            hits = []
            for version_id, resource_id in kwargs["authorized_versions"].items():
                item = SimpleNamespace(version_id=version_id, resource_id=resource_id, course_ref=kwargs["course_ref"], chapter_ref=None)
                hits.append(HybridRawSearchHit(version_id, 0.9 if kwargs["vector_name"] == HYBRID_DENSE_VECTOR else 0.6,
                    _hybrid_payload(item, owner_user_id=kwargs["owner_user_id"], scope=scope),
                    kwargs["collection_name"], kwargs["vector_name"]))
            return hits
        def close(self): pass

    def candidate(course: str, scope: str) -> LibrarySearchCandidate:
        return LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None,
            scope=scope, lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1")

    candidates = [candidate("course/a", "public"), candidate("course/b", "public"), candidate("course/b", "private")]
    store, embedder = _HybridQdrant(), _HybridEmbedder()
    execution = HybridLibrarySearchPipeline(qdrant=store, embedder=embedder).search_with_query_vectors(
        query="question", candidates=candidates, owner_user_id="student@example.invalid",
    )

    assert embedder.calls == 1
    # (course, scope) groups x (dense, sparse): every query names exactly its own course's versions.
    assert len(store.calls) == 6
    for call in store.calls:
        expected = {c.version_id for c in candidates if c.course_ref == call["course_ref"]
                    and (c.scope == "private") == (call["collection_name"] == HYBRID_STUDENT_COLLECTION)}
        assert set(call["authorized_versions"]) == expected
        assert (call["owner_user_id"] is not None) == (call["collection_name"] == HYBRID_STUDENT_COLLECTION)
    assert {hit.payload["course_ref"] for hit in execution.hits} == {"course/a", "course/b"}
    assert len(execution.hits) == 3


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


def _hybrid_candidates():
    course = _context().course_ref
    return [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="private", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None, scope="public", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1"),
    ]


def test_student_facing_search_never_requests_the_recall_sweep(forbid_search_http) -> None:
    """The live path must not inherit the evaluation profile.

    ``compose_native_library_context`` hands the *same* pipeline to the
    student chat job runner and to the evaluation entrypoint, so the live
    default is the only thing standing between a student request and the wider
    ``recall`` sweep.
    """

    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search(
        query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
    )

    dense_profiles = [call["search_profile"] for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_DENSE_VECTOR]
    assert dense_profiles == [SEARCH_PROFILE_LIVE, SEARCH_PROFILE_LIVE]
    assert SEARCH_PROFILE_RECALL not in {call.get("search_profile") for call in hybrid_qdrant.calls}


def test_evaluation_search_requests_the_recall_sweep_on_every_hnsw_backed_query(forbid_search_http) -> None:
    """The evaluation harness widens the sweep by naming the profile per call.

    Offline evaluation must not under-report recall because of a latency-tuned
    sweep, so it passes ``recall`` explicitly rather than relying on a
    construction-time default that the live caller would share.
    """

    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search_with_query_vectors(
        query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
        search_profile=SEARCH_PROFILE_RECALL,
    )

    dense_calls = [call for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_DENSE_VECTOR]
    assert [call["search_profile"] for call in dense_calls] == [SEARCH_PROFILE_RECALL, SEARCH_PROFILE_RECALL]
    # The sparse representation is an inverted index with no HNSW graph, so no
    # sweep width is named for it at all -- the store resolves
    # ``search_params=None`` there whatever profile a caller asks for.
    sparse_calls = [call for call in hybrid_qdrant.calls if call["vector_name"] == HYBRID_SPARSE_VECTOR]
    assert sparse_calls and all("search_profile" not in call for call in sparse_calls)
    # The direction is the point: recall widens the sweep rather than trimming
    # it, because latency was not ef-bound at the measured scale.
    defaults = LibraryQdrantSettings()
    assert defaults.hnsw_ef(SEARCH_PROFILE_RECALL) > defaults.hnsw_ef(SEARCH_PROFILE_LIVE)


@pytest.mark.parametrize("profile", ["neighbor", "fastest-possible", ""])
def test_search_refuses_an_unknown_or_non_query_profile_before_embedding_or_qdrant_io(profile, forbid_search_http) -> None:
    """A bad profile is a refusal, never a paid embedding call.

    ``neighbor`` is rejected here on purpose: adjacent-chunk expansion is
    searched exactly and resolves its own profile inside the store, so it is
    not a sweep a query caller may select.
    """

    hybrid_qdrant, hybrid_embedder = _hybrid_profile_doubles()
    with pytest.raises(LibraryConflict, match="search profile is invalid"):
        HybridLibrarySearchPipeline(qdrant=hybrid_qdrant, embedder=hybrid_embedder).search(
            query="question", candidates=_hybrid_candidates(), owner_user_id="student@example.invalid",
            search_profile=profile,
        )
    assert hybrid_qdrant.calls == []


# ---------------------------------------------------------------------------
# The writer owns the index; the reader sees it only through the read port.
# ---------------------------------------------------------------------------

_WRITE_OPERATIONS = frozenset({"provision", "upsert_verified", "delete_version"})


def _public_methods(owner: type) -> set[str]:
    return {name for name, value in vars(owner).items() if callable(value) and not name.startswith("_")}


@pytest.mark.parametrize(("port", "store"), [(LibraryHybridIndexReader, LibraryHybridQdrantStore)])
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
    assert on_store == {"verify_ready", "close", "search_authorized_versions", "search_authorized_versions_many"}
    assert on_store <= _public_methods(LibraryHybridIndexReader)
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


class _MemoryHybridStore(LibraryHybridQdrantStore):
    # qdrant-client local mode does not persist payload indexes, so the index
    # schema check is skipped here; the schema is pinned in test_hybrid_qdrant.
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
    from scr.stores.library.search_pipeline import HybridLibraryPipelineReadiness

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
        hybrid_store = _MemoryHybridStore(client=client)
        writer = LibraryIndexPipeline(
            originals=SimpleNamespace(), hybrid_qdrant=hybrid_store, hybrid_embedder=_TextHybridEmbedder(),
        )
        written = [context("private", "hybrid-v1"), context("public", "hybrid-v1")]
        for offset, item in enumerate(written, start=2):
            texts = _CORPUS[offset:offset + 3]
            chunks = [LibraryExtractedChunk(index=i, text=text, page=1) for i, text in enumerate(texts)]
            manifest = json.dumps({"format": "library-extraction-v2", "chunks": [
                {"index": chunk.index, "page": 1, "text": chunk.text} for chunk in chunks
            ]})
            writer.index(context=item, chunks=chunks, extraction_manifest=manifest)
    created = sorted(item.name for item in client.get_collections().collections)
    owner = "student@example.invalid"
    query = "optic nerve vision pressure"

    hybrid_candidates = [candidate(written[0]), candidate(written[1])]
    hybrid = HybridLibrarySearchPipeline(qdrant=hybrid_store, embedder=_TextHybridEmbedder(),
        # Pinned: these rankings were recorded with the equal-vote RRF.
        fusion=HybridFusionSettings(fusion="rrf")).search_with_query_vectors(
        query=query, candidates=hybrid_candidates, owner_user_id=owner, limit=4,
    )
    (embedding,) = _TextHybridEmbedder().embed_texts([query])
    raw: dict[str, list] = {HYBRID_DENSE_VECTOR: [], HYBRID_SPARSE_VECTOR: []}
    for item, collection, scoped_owner in (
        (written[0], HYBRID_STUDENT_COLLECTION, owner), (written[1], HYBRID_UNIVERSITY_COLLECTION, None),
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
        HybridLibraryPipelineReadiness(qdrant=_MemoryHybridStore(client=empty), embedder=_TextHybridEmbedder()).check_ready()
    assert empty.get_collections().collections == []


# ---------------------------------------------------------------------------
# The original pre-split rankings used overlapping, numerically tied vectors.
# These updated pins use distinct public vectors (2026-11-25); exact ties are
# covered separately with controlled raw scores below.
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
    from scr.stores.library.search_pipeline import HybridLibrarySearchPipeline

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # local mode: "Payload indexes have no effect"
        client = QdrantClient(":memory:")
        hybrid_store = _MemoryHybridStore(client=client)
        writer = LibraryIndexPipeline(
            originals=SimpleNamespace(), hybrid_qdrant=hybrid_store, hybrid_embedder=_TextHybridEmbedder(),
        )
        # Use overlapping source texts, but distinguish public embeddings to avoid
        # architecture-dependent ordering of nearly equal dense scores.
        written = [
            _pinned_context(name, scope=scope, profile="hybrid-v1")
            for name, scope in (("hybrid-private", "private"), ("hybrid-public", "public"))
        ]
        for offset, item in enumerate(written, start=2):
            texts = _CORPUS[offset:offset + 3]
            if item.scope == "public":
                texts = tuple("public " + text for text in texts)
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
    hybrid = HybridLibrarySearchPipeline(qdrant=hybrid_store, embedder=_TextHybridEmbedder(),
        # Pinned: these rankings were recorded with the equal-vote RRF.
        fusion=HybridFusionSettings(fusion="rrf"))
    rankings: dict[str, list[list[object]]] = {}
    for query in _PINNED_QUERIES:
        for profile in (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL):
            fused = hybrid.search_with_query_vectors(
                query=query, candidates=[candidate(written[0]), candidate(written[1])],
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



_PINNED_EXPECTED: dict[str, list[list[object]]] = {'hybrid|live|cornea lens light': [['af1cea82-f7cc-5551-bd2a-74766ebea81a',
                                    'student_materials_hybrid_v1',
                                    1,
                                    0.307393,
                                    1.25,
                                    1.0],
                                   ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                    'university_materials_hybrid_v1',
                                    0,
                                    0.135935,
                                    1.25,
                                    0.666667],
                                   ['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                    'student_materials_hybrid_v1',
                                    2,
                                    -0.108922,
                                    0.333333,
                                    0.416667],
                                   ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                    'university_materials_hybrid_v1',
                                    1,
                                    -0.435086,
                                    0.333333,
                                    0.342857]],
 'hybrid|live|optic nerve vision pressure': [['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                              'student_materials_hybrid_v1',
                                              2,
                                              0.056894,
                                              0.05,
                                              0.666667],
                                             ['4f7a221d-e72c-5c27-b188-7ea5b240a641',
                                              'student_materials_hybrid_v1',
                                              0,
                                              -0.215553,
                                              0.125,
                                              0.642857],
                                             ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                              'university_materials_hybrid_v1',
                                              0,
                                              0.276532,
                                              None,
                                              0.5],
                                             ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                              'university_materials_hybrid_v1',
                                              1,
                                              0.010156,
                                              0.041667,
                                              0.45]],
 'hybrid|live|retina rods cones macula': [['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52',
                                           'university_materials_hybrid_v1',
                                           2,
                                           -0.252803,
                                           0.111111,
                                           0.666667],
                                          ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                           'university_materials_hybrid_v1',
                                           0,
                                           0.074542,
                                           None,
                                           0.5],
                                          ['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                           'student_materials_hybrid_v1',
                                           2,
                                           -0.129712,
                                           None,
                                           0.333333],
                                          ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                           'university_materials_hybrid_v1',
                                           1,
                                           -0.131587,
                                           None,
                                           0.25]],
 'hybrid|recall|cornea lens light': [['af1cea82-f7cc-5551-bd2a-74766ebea81a',
                                      'student_materials_hybrid_v1',
                                      1,
                                      0.307393,
                                      1.25,
                                      1.0],
                                     ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                      'university_materials_hybrid_v1',
                                      0,
                                      0.135935,
                                      1.25,
                                      0.666667],
                                     ['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                      'student_materials_hybrid_v1',
                                      2,
                                      -0.108922,
                                      0.333333,
                                      0.416667],
                                     ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                      'university_materials_hybrid_v1',
                                      1,
                                      -0.435086,
                                      0.333333,
                                      0.342857]],
 'hybrid|recall|optic nerve vision pressure': [['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                                'student_materials_hybrid_v1',
                                                2,
                                                0.056894,
                                                0.05,
                                                0.666667],
                                               ['4f7a221d-e72c-5c27-b188-7ea5b240a641',
                                                'student_materials_hybrid_v1',
                                                0,
                                                -0.215553,
                                                0.125,
                                                0.642857],
                                               ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                                'university_materials_hybrid_v1',
                                                0,
                                                0.276532,
                                                None,
                                                0.5],
                                               ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                                'university_materials_hybrid_v1',
                                                1,
                                                0.010156,
                                                0.041667,
                                                0.45]],
 'hybrid|recall|retina rods cones macula': [['dfdcfb2a-40e7-51ad-8011-8ec7510f4c52',
                                             'university_materials_hybrid_v1',
                                             2,
                                             -0.252803,
                                             0.111111,
                                             0.666667],
                                            ['1e4adc05-0171-5830-8f94-6bf42a1ea7b0',
                                             'university_materials_hybrid_v1',
                                             0,
                                             0.074542,
                                             None,
                                             0.5],
                                            ['8250f251-dda9-5092-baf2-fd9dc6173e8b',
                                             'student_materials_hybrid_v1',
                                             2,
                                             -0.129712,
                                             None,
                                             0.333333],
                                            ['210ed6a5-7453-5bd0-85fc-fe1604a67664',
                                             'university_materials_hybrid_v1',
                                             1,
                                             -0.131587,
                                             None,
                                             0.25]]}


def test_search_returns_the_pre_split_rankings_for_fixed_queries() -> None:
    """Hybrid live and recall rankings use distinct public and private vectors.

    Fixed queries pin IDs, collections, chunk indexes and scores without
    depending on the order of near-identical floating-point scores.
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


def test_rrf_orders_controlled_scores_and_breaks_exact_ties_by_id() -> None:
    from scr.stores.library.hybrid_qdrant import fuse_global_rrf

    ids = sorted((uuid4(), uuid4()), key=str)
    candidate = SimpleNamespace(resource_id=uuid4(), version_id=uuid4(),
                                course_ref=_context().course_ref, chapter_ref=None)
    payload = _hybrid_payload(candidate, owner_user_id=None, scope="public")

    def hit(index, score, vector):
        return HybridRawSearchHit(ids[index], score, payload, HYBRID_UNIVERSITY_COLLECTION, vector)

    exact_tie = fuse_global_rrf(dense_hits=[hit(1, 0.8, HYBRID_DENSE_VECTOR), hit(0, 0.8, HYBRID_DENSE_VECTOR)],
                                sparse_hits=[], limit=2)
    assert [h.id for h in exact_tie] == ids
    assert [h.fused_rank_score for h in exact_tie] == pytest.approx([1 / 2, 1 / 3])

    fused_tie = fuse_global_rrf(dense_hits=[hit(0, 0.9, HYBRID_DENSE_VECTOR), hit(1, 0.3, HYBRID_DENSE_VECTOR)],
                                sparse_hits=[hit(1, 0.9, HYBRID_SPARSE_VECTOR), hit(0, 0.3, HYBRID_SPARSE_VECTOR)], limit=2)
    assert [h.id for h in fused_tie] == ids
    assert [h.fused_rank_score for h in fused_tie] == pytest.approx([5 / 6, 5 / 6])


def test_search_many_embeds_every_text_once_and_equals_one_search_per_text():
    """Plan 2026-11-11 wave 2.2a: one embedding request; each text's hits are its own search's."""

    class _Embedder:
        def __init__(self): self.calls = []
        def embed_texts(self, texts, *, timeout_seconds):
            self.calls.append(list(texts))
            return [SimpleNamespace(dense=(0.1 * (1 + len(text) % 3),) * VECTOR_SIZE, sparse_indices=(len(text),),
                                    sparse_values=(0.2,)) for text in texts]
        def close(self): pass

    class _Qdrant:
        def __init__(self): self.calls = []
        def search_authorized_versions(self, **kwargs):
            self.calls.append(kwargs)
            key = kwargs.get("dense_query") or kwargs.get("sparse_indices")
            values = []
            for rank, (version_id, resource_id) in enumerate(kwargs["authorized_versions"].items()):
                candidate = SimpleNamespace(version_id=version_id, resource_id=resource_id,
                                            course_ref=kwargs["course_ref"], chapter_ref=None)
                score = (hash(key) % 100) / 100 + rank * 0.01
                values.append(HybridRawSearchHit(version_id, score, _hybrid_payload(candidate, owner_user_id=None, scope="public"),
                                                 kwargs["collection_name"], kwargs["vector_name"]))
            return values
        def close(self): pass

    course = _context().course_ref
    candidates = [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None,
                               scope="public", lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
                               index_profile="hybrid-v1")
        for _ in range(3)
    ]
    texts = ("user: myopia", "myopia definition", "user: lens power?")
    batched_embedder = _Embedder()
    many = HybridLibrarySearchPipeline(qdrant=_Qdrant(), embedder=batched_embedder).search_many_with_query_vectors(
        queries=texts, candidates=candidates, owner_user_id="student@example.invalid",
    )
    single_embedder = _Embedder()
    single = [
        HybridLibrarySearchPipeline(qdrant=_Qdrant(), embedder=single_embedder).search_with_query_vectors(
            query=text, candidates=candidates, owner_user_id="student@example.invalid",
        )
        for text in texts
    ]
    assert batched_embedder.calls == [list(texts)] and len(single_embedder.calls) == 3
    assert [[(hit.id, hit.fused_rank_score) for hit in run.hits] for run in many] == \
        [[(hit.id, hit.fused_rank_score) for hit in run.hits] for run in single]


def test_batched_qdrant_reads_fuse_each_text_exactly_like_its_own_search():
    """Plan 2026-11-11 wave 2.2b: one batched call; per-text hits equal the per-read path."""

    from scr.stores.library.hybrid_qdrant import HYBRID_SPARSE_VECTOR as _SPARSE

    class _Embedder:
        def embed_texts(self, texts, *, timeout_seconds):
            return [SimpleNamespace(dense=(0.1 * (1 + i),) * VECTOR_SIZE,
                                    sparse_indices=(() if i == 1 else (i + 1,)), sparse_values=(() if i == 1 else (0.3,)))
                    for i, _ in enumerate(texts)]
        def close(self): pass

    class _Qdrant:
        def __init__(self): self.single = 0; self.batched = 0
        def search_authorized_versions(self, **kwargs):
            self.single += 1
            key = kwargs.get("dense_query") or kwargs.get("sparse_indices")
            hits = []
            for rank, (version_id, resource_id) in enumerate(sorted(kwargs["authorized_versions"].items())):
                candidate = SimpleNamespace(version_id=version_id, resource_id=resource_id,
                                            course_ref=kwargs["course_ref"], chapter_ref=None)
                scope = "private" if kwargs["collection_name"] == HYBRID_STUDENT_COLLECTION else "public"
                hits.append(HybridRawSearchHit(version_id, ((hash(key) + rank) % 97) / 97,
                                               _hybrid_payload(candidate, owner_user_id=kwargs["owner_user_id"], scope=scope),
                                               kwargs["collection_name"], kwargs["vector_name"]))
            return hits
        def search_authorized_versions_many(self, *, searches, timeout_seconds=None):
            self.batched += 1
            single = self.single
            out = [self.search_authorized_versions(**search) for search in searches]
            self.single = single
            return out
        def close(self): pass

    course = _context().course_ref
    candidates = [
        LibrarySearchCandidate(resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None,
                               scope=scope, lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"),
                               index_profile="hybrid-v1")
        for scope in ("public", "public", "private")
    ]
    texts = ("user: a", "b b", "user: c?")
    old_qdrant, new_qdrant = _Qdrant(), _Qdrant()
    old = HybridLibrarySearchPipeline(qdrant=old_qdrant, embedder=_Embedder()).search_many_with_query_vectors(
        queries=texts, candidates=candidates, owner_user_id="student@example.invalid")
    new = HybridLibrarySearchPipeline(qdrant=new_qdrant, embedder=_Embedder(), qdrant_batched=True) \
        .search_many_with_query_vectors(queries=texts, candidates=candidates, owner_user_id="student@example.invalid")
    assert [[(h.id, h.fused_rank_score) for h in run.hits] for run in new] == \
        [[(h.id, h.fused_rank_score) for h in run.hits] for run in old]
    assert new_qdrant.batched == 1 and new_qdrant.single == 0 and old_qdrant.single == 10
    assert _SPARSE == "sparse"
