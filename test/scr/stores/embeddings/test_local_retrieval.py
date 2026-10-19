"""The local service contract is checked at the HTTP boundary, including pins."""

import json
import os
from dataclasses import replace

import httpx
import pytest

from scr.stores.embeddings.local_retrieval import LocalPins, LocalRetrievalClient, LocalRetrievalUnavailable
from scr.stores.embeddings.retrieval_cache import RetrievalCache

PINS = LocalPins("bge-m3", "a" * 64, "b" * 64)


def client_for(handler, pins=PINS):
    return LocalRetrievalClient(
        base_url="https://retrieval.test.invalid",
        approved_origin="https://retrieval.test.invalid",
        credential=os.urandom(32).hex(),
        pins=pins,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def response_for(request, *, mutate=None):
    body = json.loads(request.content)
    rows = []
    for i, _t in enumerate(body.get("input", body.get("documents", []))):
        row = {"index": i, "relevance_score": float(i), "embedding": [float(i + 1)] * 1024, "sparse_embedding": {"indices": [2, 9], "values": [0.1, 0.8]}}
        rows.append(row)
    result = {k: body[k] for k in ("model", "model_digest", "tokenizer_digest")}
    if "normalization" in body:
        result["normalization"] = body["normalization"]
    result["data"] = list(reversed(rows))
    if mutate:
        mutate(result)
    return httpx.Response(200, content=json.dumps(result).encode(), headers={"content-type": "application/json"})


@pytest.mark.parametrize("hybrid,path", [(False, "/v1/embeddings"), (True, "/v1/hybrid/embeddings")])
def test_local_endpoints_preserve_index_pairing_and_explicit_batch_priority(hybrid, path):
    calls = []

    def handler(req):
        calls.append(req)
        return response_for(req)

    client = client_for(handler)
    result = client.embed_documents({"one": "Arabic عربي", "two": "second"}, hybrid=hybrid)
    assert list(result) == ["one", "two"]
    first = result["one"].dense if hybrid else result["one"]
    assert first == (1.0,) * 1024
    assert calls[0].url.path == path
    assert calls[0].headers["x-raven-priority"] == "batch"
    body = json.loads(calls[0].content)
    assert body["priority"] == "batch" and body["model_digest"] == PINS.model_digest and body["tokenizer_digest"] == PINS.tokenizer_digest
    assert calls[0].headers["authorization"].startswith("Bearer ")


def test_local_rerank_has_interactive_priority_and_checks_request_local_pins():
    pins = replace(PINS, model="bge-reranker-v2-m3")
    seen = []

    def handler(req):
        seen.append(req)
        return response_for(req)

    scores = client_for(handler, pins).score("query", ["a", "b"])
    assert scores == [0.0, 1.0]
    assert seen[0].url.path == "/v1/rerank"
    assert json.loads(seen[0].content)["priority"] == "interactive"


@pytest.mark.parametrize("field,value", [("model_digest", "f" * 64), ("tokenizer_digest", "e" * 64), ("normalization", "none"), ("model", "other")])
def test_same_dimension_never_overrides_model_tokenizer_normalization_pin_mismatch(field, value):
    client = client_for(lambda req: response_for(req, mutate=lambda p: p.__setitem__(field, value)))
    with pytest.raises(LocalRetrievalUnavailable, match="response_invalid"):
        client.embed_texts(["query"])


@pytest.mark.parametrize(
    "mutation",
    [
        lambda p: p["data"][0].__setitem__("index", True),
        lambda p: p["data"].append(p["data"][0]),
        lambda p: p["data"][0].__setitem__("embedding", [1.0] * 10),
        lambda p: p["data"][0].__setitem__("embedding", [float("nan")] * 1024),
        lambda p: p["data"][0].__setitem__("sparse_embedding", {"indices": [2, 2], "values": [1.0, 1.0]}),
        lambda p: p["data"][0].__setitem__("sparse_embedding", {"indices": [True], "values": [1.0]}),
        lambda p: p["data"][0].__setitem__("sparse_embedding", {"indices": [2], "values": [-1.0]}),
    ],
)
def test_invalid_dense_sparse_and_index_values_fail_without_fallback(mutation):
    client = client_for(lambda req: response_for(req, mutate=mutation))
    with pytest.raises(LocalRetrievalUnavailable):
        client.embed_texts(["q"], hybrid=True)


@pytest.mark.parametrize("status", [301, 302, 429, 503])
def test_no_redirect_no_retry_no_remote_fallback(status):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(status, headers={"location": "https://external.test.invalid"}, text="TEST-CANARY")

    client = client_for(handler)
    with pytest.raises(LocalRetrievalUnavailable, match="local_retrieval_refused"):
        client.embed_texts(["q"])
    assert len(calls) == 1


def test_network_failure_is_content_free_and_never_fabricates_vectors():
    def handler(req):
        raise httpx.ReadTimeout("TEST-CANARY", request=req)

    client = client_for(handler)
    with pytest.raises(LocalRetrievalUnavailable) as error:
        client.embed_texts(["TEST-CANARY"])
    assert "TEST-CANARY" not in str(error.value)


def test_token_sized_batches_are_smaller_for_long_documents_and_plan_before_dispatch():
    sizes = []

    def handler(req):
        sizes.append(len(json.loads(req.content)["input"]))
        return response_for(req)

    client = client_for(handler)
    client.embed_documents({str(i): "x" * 6000 for i in range(5)})
    assert sizes == [2, 2, 1]
    sizes.clear()
    with pytest.raises(ValueError, match="local_token_limit"):
        client.embed_documents({"valid": "x", "too-long": "x" * 8192})
    assert sizes == []


def test_exact_batch_tokenizer_must_be_pinned():
    with pytest.raises(ValueError, match="batch_tokenizer_pin_mismatch"):
        LocalRetrievalClient(base_url="https://local.test.invalid", approved_origin="https://local.test.invalid", credential=os.urandom(32).hex(), pins=PINS, token_counter=lambda s: len(s))


@pytest.mark.parametrize(
    "url", ["https://external.test.invalid", "http://retrieval.test.invalid", "https://a:b@retrieval.test.invalid", "https://retrieval.test.invalid/other", "https://retrieval.test.invalid?x=1"]
)
def test_url_must_match_approved_local_origin_without_credentials_queries_or_path(url):
    with pytest.raises(ValueError, match="approved_local_origin_required"):
        LocalRetrievalClient(base_url=url, approved_origin="https://retrieval.test.invalid", credential=os.urandom(32).hex(), pins=PINS)


def test_vector_cache_is_scoped_hmac_pinned_bounded_and_expires_at_fifteen_minutes():
    clock = [1.0]
    cache = RetrievalCache(hmac_key=os.urandom(32), clock=lambda: clock[0], capacity=2)
    params = {"tenant": "tenant", "owner": "owner", "query": "TEST-QUERY-CANARY", "model_digest": "a" * 64, "tokenizer_digest": "b" * 64, "normalization": "l2"}
    key = cache.query_key(**params)
    cache.put(key, (1.0, 2.0))
    assert cache.get(key) == (1.0, 2.0)
    for field in ("tenant", "owner", "query", "model_digest", "tokenizer_digest", "normalization"):
        other = cache.query_key(**{**params, field: "other"})
        assert key != other and cache.get(other) is None
    assert "TEST-QUERY-CANARY" not in repr(cache._entries)
    clock[0] = 901
    assert cache.get(key) is None
    with pytest.raises(ValueError):
        RetrievalCache(hmac_key=os.urandom(32), ttl_seconds=901)
    with pytest.raises(ValueError, match="numeric_vectors_or_scores_only"):
        cache.put(key, ("ANSWER-CANARY",))


def test_rerank_cache_requires_candidate_digests_and_preserves_order():
    cache = RetrievalCache(hmac_key=os.urandom(32))
    params = {"tenant": "tenant", "owner": "owner", "query": "query", "model_digest": "a" * 64, "tokenizer_digest": "b" * 64}
    a = cache.rerank_key(**params, candidates=[("chunk", "a" * 64, "tuple"), ("other", "b" * 64, "tuple")])
    for candidates in (
        [("chunk", "c" * 64, "tuple"), ("other", "b" * 64, "tuple")],
        [("other", "b" * 64, "tuple"), ("chunk", "a" * 64, "tuple")],
        [("chunk", "a" * 64, "different"), ("other", "b" * 64, "tuple")],
    ):
        assert a != cache.rerank_key(**params, candidates=candidates)
