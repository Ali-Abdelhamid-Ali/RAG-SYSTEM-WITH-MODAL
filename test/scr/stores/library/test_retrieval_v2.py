import os
from types import SimpleNamespace

import pytest

from contracts.assistant_v2.rules import ContractRefusal, dependency_hash
from scr.stores.embeddings.retrieval_cache import RetrievalCache
from scr.stores.library.indexing_v2 import TupleIndexPipeline
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.retrieval_v2 import RetrievalContextBuilder, candidate_dependency, citation, materialize_and_rerank, scope_digest
from scr.stores.library.tuple_schema import RetrievalRefused
from test.scr.stores.library.v2_support import NOW, SCHEMA, VECTOR, Chunks, Derivatives, Ledger, Permits, binding, index, manifest, permit, point, resource, scope, text_store


class Embeddings:
    model_digest = SCHEMA.model_digest
    tokenizer_digest = SCHEMA.tokenizer_digest
    pins = SimpleNamespace(normalization=SCHEMA.normalization, dimension=1024)

    def __init__(self):
        self.calls = []

    def embed_texts(self, texts, **kwargs):
        self.calls.append((texts, kwargs))
        return [VECTOR for _ in texts]

    def embed_documents(self, texts, **kwargs):
        self.calls.append((texts, kwargs))
        return {k: VECTOR for k in texts}


def test_candidate_context_has_metadata_only_and_neighbors_are_filtered_before_text_gate():
    boundary, _ = index()
    res = resource()
    boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(), points=[point(index=i) for i in range(3)])
    foreign = resource(semester_id="other")
    boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(foreign), points=[point(foreign)])
    grants = Permits()
    embeddings = Embeddings()
    p = grants.issue(permit(stage="scope", hash=scope_digest(scope())))
    builder = RetrievalContextBuilder(boundary=boundary, embeddings=embeddings, permits=grants, now_ms=lambda: NOW)
    result = builder.candidates(permit=p, binding=binding(), scope=scope(), query="query", limit=1, neighbors=True)
    assert len(result) >= 2 and all(c.resource == res for c in result)
    assert all("text" not in c.__dict__ for c in result)
    assert embeddings.calls[0][1]["priority"] == "interactive"
    assert citation(result[0])["resource"] == res.model_dump(mode="json")
    assert candidate_dependency(result[0]).dependency_id == result[0].chunk_id


def test_scope_permit_is_consumed_on_cache_hit_before_any_index_read():
    boundary, _ = index()
    grants = Permits()
    embeddings = Embeddings()
    cache = RetrievalCache(hmac_key=os.urandom(32))
    builder = RetrievalContextBuilder(boundary=boundary, embeddings=embeddings, permits=grants, vector_cache=cache, now_ms=lambda: NOW)
    p = grants.issue(permit(stage="scope", hash=scope_digest(scope())))
    builder.candidates(permit=p, binding=binding(), scope=scope(), query="query")
    p2 = grants.issue(permit(stage="scope", hash=scope_digest(scope()), identifier="second"))
    builder.candidates(permit=p2, binding=binding(), scope=scope(), query="query")
    assert len(embeddings.calls) == 1 and len(grants.calls) == 2
    with pytest.raises(ContractRefusal, match="permit_used"):
        builder.candidates(permit=p2, binding=binding(), scope=scope(), query="query")


def test_pipeline_encrypts_before_publishing_and_allows_no_text_or_titles_in_payload():
    boundary, _ = index()
    grants = Permits()
    chunks = Chunks()
    store = text_store(chunks=chunks, permits=grants)
    ledger = Ledger()
    writer = MediatedWriter(boundary=boundary, ledger=ledger, derivatives=Derivatives())
    embeddings = Embeddings()
    pipeline = TupleIndexPipeline(schema=SCHEMA, embeddings=embeddings, text_store=store, writer=writer)
    points = pipeline.index(scope=scope(), resource=resource(), chunks={0: b"first", 1: b"second"}, generation=1)
    assert len(chunks.writes) == 1 and len(chunks.writes[0]) == 2
    assert all(b"first" not in row.ciphertext and b"second" not in row.ciphertext for row in chunks.rows.values())
    assert all("text" not in p.payload and "source_name" not in p.payload for p in points)
    assert embeddings.calls[0][1] == {"priority": "batch", "hybrid": False}


def test_text_and_rerank_cache_hit_still_require_a_new_permit_and_exact_dependencies():
    boundary, _ = index()
    grants = Permits()
    chunks = Chunks()
    store = text_store(chunks=chunks, permits=grants)
    rows = store.seal_batch(resource=resource(), chunks={0: b"chunk"})
    boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(), points=[point()])
    candidates = boundary.search(collection=SCHEMA.collection("academic"), scope=scope(), dense=VECTOR)
    m = manifest(candidate_dependency(candidates[0]))
    cache = RetrievalCache(hmac_key=os.urandom(32))
    calls = []
    reranker = SimpleNamespace(model_digest="3" * 64, tokenizer_digest="8" * 64, score=lambda query, docs, **kwargs: calls.append((query, docs, kwargs)) or [0.9])
    for identifier in ("first", "second"):
        p = grants.issue(permit(hash=dependency_hash(m), identifier=identifier))
        output, scores = materialize_and_rerank(text_store=store, permit=p, manifest=m, scope=scope(), candidates=candidates, query="query", reranker=reranker, cache=cache)
        assert output == {rows[0].chunk_id: b"chunk"} and scores == (0.9,)
    assert len(calls) == 1 and len(grants.calls) == 2 and len(chunks.reads) == 2
    with pytest.raises(ContractRefusal, match="permit_used"):
        materialize_and_rerank(text_store=store, permit=p, manifest=m, scope=scope(), candidates=candidates, query="query", reranker=reranker, cache=cache)
    assert len(calls) == 1


def test_materialization_mismatch_is_refused_before_text_store():
    fake = SimpleNamespace(read=lambda **_: pytest.fail("no text access"))
    with pytest.raises(RetrievalRefused, match="dependency_mismatch"):
        materialize_and_rerank(
            text_store=fake, permit=None, manifest=manifest(), scope=scope(), candidates=[SimpleNamespace(chunk_id="chunk", chunk_digest="d" * 64, resource=resource())], query="query", reranker=None
        )


def test_hybrid_candidate_context_uses_both_filtered_branches_and_exact_neighbors():
    from scr.stores.embeddings.local_retrieval import LocalHybridEmbedding

    boundary, _ = index()
    boundary.upsert_readback(collection=SCHEMA.collection("academic", hybrid=True), scope=scope(), points=[point(index=i) for i in range(3)], hybrid=True)

    class HybridEmbeddings(Embeddings):
        def embed_texts(self, texts, **kwargs):
            assert kwargs == {"priority": "interactive", "hybrid": True}
            return [LocalHybridEmbedding(VECTOR, (3,), (0.5,))]

    grants = Permits()
    p = grants.issue(permit(stage="scope", hash=scope_digest(scope())))
    builder = RetrievalContextBuilder(boundary=boundary, embeddings=HybridEmbeddings(), permits=grants, now_ms=lambda: NOW)
    candidates = builder.candidates(permit=p, binding=binding(), scope=scope(), query="query", hybrid=True, neighbors=True, limit=1)
    assert len(candidates) >= 2 and all(c.resource == resource() for c in candidates)
    assert candidates[0].score == pytest.approx(2 / 3)
    assert all("text" not in c.__dict__ for c in candidates)


def test_model_or_tokenizer_pin_mismatch_refuses_pipeline_and_context_before_any_work():
    boundary, _ = index()
    embeddings = Embeddings()
    embeddings.tokenizer_digest = "f" * 64
    with pytest.raises(RetrievalRefused, match="embedding_pins_incompatible"):
        RetrievalContextBuilder(boundary=boundary, embeddings=embeddings, permits=Permits())
    with pytest.raises(RetrievalRefused, match="embedding_pins_incompatible"):
        TupleIndexPipeline(schema=SCHEMA, embeddings=embeddings, text_store=None, writer=None)


@pytest.mark.parametrize('cap,expected', [(None, 10), ('1', 1), ('20', 20)])
def test_runner_caps_candidates_before_text_checkpoint(monkeypatch, cap, expected):
    from scr.stores.library.retrieval_v2 import RunnerRetrieval

    if cap is None:
        monkeypatch.delenv('RETRIEVAL_RERANK_CAP', raising=False)
    else:
        monkeypatch.setenv('RETRIEVAL_RERANK_CAP', cap)
    boundary, _ = index()
    boundary.upsert_readback(collection=SCHEMA.collection('academic'), scope=scope(), points=[point(index=i) for i in range(25)])
    runner = RunnerRetrieval(boundary=boundary, embeddings=Embeddings(), reranker=None)
    found = runner.search(question='query', scope=scope())
    assert len(found) == expected


@pytest.mark.parametrize('cap', ['0', '21', 'wrong'])
def test_invalid_cap_fails_closed(monkeypatch, cap):
    from scr.stores.library.retrieval_v2 import rerank_cap

    monkeypatch.setenv('RETRIEVAL_RERANK_CAP', cap)
    with pytest.raises(RetrievalRefused, match='rerank_cap_invalid'): rerank_cap()


def test_oversized_rerank_refused_before_text_or_model():
    from scr.stores.library.retrieval_v2 import RunnerRetrieval

    fake = SimpleNamespace(read=lambda **_: pytest.fail('text read'), score=lambda *_args, **_kw: pytest.fail('model called'))
    with pytest.raises(RetrievalRefused, match='rerank_cap_exceeded'):
        materialize_and_rerank(text_store=fake, permit=None, manifest=manifest(), scope=scope(),
                              candidates=[None]*11, query='query', reranker=fake)
    runner = RunnerRetrieval(boundary=None, embeddings=None, reranker=fake)
    with pytest.raises(RetrievalRefused, match='rerank_cap_exceeded'):
        runner.rerank(question='query', texts={str(i): b'synthetic' for i in range(11)})


@pytest.mark.parametrize('dense,rerank', [(True, 0), (float('nan'), 0), (1.1, 0), (0.4, float('inf')), (0.4, '0'), (0.4, -0.1), (0.4, 1.1)])
def test_runner_refuses_invalid_relevance_configuration(dense, rerank):
    from scr.stores.library.retrieval_v2 import RunnerRetrieval

    with pytest.raises(RetrievalRefused, match='relevance_threshold_invalid'):
        RunnerRetrieval(boundary=None, embeddings=None, reranker=None, min_dense_score=dense, min_rerank_score=rerank)


@pytest.mark.parametrize('threshold,expected', [(0.5, ['b', 'c']), (0.8, ['b']), (1.0, [])])
def test_runner_reranker_applies_explicit_sigmoid_score_cutoff(threshold, expected):
    from scr.stores.library.retrieval_v2 import RunnerRetrieval

    reranker = SimpleNamespace(score=lambda *_args, **_kwargs: [-100., .9, .5])
    runner = RunnerRetrieval(boundary=None, embeddings=None, reranker=reranker, min_rerank_score=threshold)
    assert runner.rerank(question='query', texts={'a': b'a', 'b': b'b', 'c': b'c'}) == expected
