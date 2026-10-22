"""Metadata-only retrieval. Text and citations are separate trusted operations."""

from __future__ import annotations

import hashlib
import math
import os
import time
from dataclasses import replace

from contracts.assistant_v2.models import Binding, PromptDependency, PromptManifest, StagePermit, TupleFilter
from contracts.assistant_v2.rules import canonical_json, validate_start

from .qdrant_boundary import Candidate
from .tuple_schema import RetrievalRefused, check_embedding_pins, checked_scope, tuple_tag


def rerank_cap():
    try:
        value = int(os.getenv('RETRIEVAL_RERANK_CAP', '10'))
    except ValueError:
        raise RetrievalRefused('rerank_cap_invalid') from None
    if not 1 <= value <= 20:
        raise RetrievalRefused('rerank_cap_invalid')
    return value


def scope_digest(scope: TupleFilter) -> str:
    return hashlib.sha256(canonical_json(checked_scope(scope).model_dump(mode="json"))).hexdigest()


def candidate_dependency(candidate: Candidate, *, neighbor=False) -> PromptDependency:
    return PromptDependency(
        dependency_id=candidate.chunk_id, kind="neighbor" if neighbor else "chunk", digest=candidate.chunk_digest, version=candidate.resource.resource_version, resource=candidate.resource
    )


def citation(candidate: Candidate) -> dict:
    """Native renderer resolves display labels/URLs from these server-side IDs."""
    return {"chunk_id": candidate.chunk_id, "chunk_index": candidate.chunk_index, "chunk_digest": candidate.chunk_digest, "resource": candidate.resource.model_dump(mode="json")}


class RetrievalContextBuilder:
    def __init__(self, *, boundary, embeddings, permits, vector_cache=None, now_ms=lambda: time.time_ns() // 1_000_000):
        self._index, self._embeddings, self._permits = boundary, embeddings, permits
        self._cache, self._now = vector_cache, now_ms
        check_embedding_pins(embeddings, boundary.schema)

    def candidates(self, *, permit: StagePermit, binding: Binding, scope: TupleFilter, query: str, limit=None, neighbors=False, hybrid=False) -> tuple[Candidate, ...]:
        scope = checked_scope(scope)
        if not isinstance(permit, StagePermit) or not isinstance(binding, Binding):
            raise RetrievalRefused("scope_permit_required")
        permit = StagePermit.model_validate(permit.model_dump(mode="json"))
        if (scope.site, scope.owner_pseudonym) != (binding.site, binding.owner_pseudonym):
            raise RetrievalRefused("dependency_mismatch")
        if not isinstance(query, str) or not query.strip() or len(query) > 16000:
            raise RetrievalRefused("query_invalid")
        limit = rerank_cap() if limit is None else limit
        if type(limit) is not int or not 1 <= limit <= 32:
            raise RetrievalRefused("candidate_limit_invalid")
        limit = min(limit, rerank_cap())
        check_embedding_pins(self._embeddings, self._index.schema)
        now = self._now()
        expected_hash = scope_digest(scope)
        validate_start(permit, now_ms=now, binding=binding, stage="scope", digest=expected_hash, consumer="runner", used=False)
        self._permits.consume(permit, binding=binding, stage="scope", dependency_hash=expected_hash, now_ms=now)
        schema = self._index.schema
        cache_key = None
        vector = None
        if self._cache and not hybrid:
            cache_key = self._cache.query_key(
                tenant=scope.site, owner=scope.owner_pseudonym, query=query, model_digest=schema.model_digest, tokenizer_digest=schema.tokenizer_digest, normalization=schema.normalization
            )
            vector = self._cache.get(cache_key)
        if vector is None:
            embedding = self._embeddings.embed_texts([query], priority="interactive", **({"hybrid": True} if hybrid else {}))[0]
            vector = tuple(embedding.dense) if hybrid else tuple(embedding)
            schema.vector(vector)
            if cache_key:
                self._cache.put(cache_key, vector)
        found, sparse_found = [], []
        for kind in ("academic", "private"):
            resources = [t for t in scope.any_of if t.kind == kind]
            if not resources:
                continue
            subset = TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=resources)
            collection = schema.collection(kind, hybrid=hybrid)
            found.extend(self._index.search(collection=collection, scope=subset, dense=vector, limit=limit, hybrid=hybrid))
            if hybrid and embedding.sparse_indices:
                sparse_found.extend(
                    self._index.search(
                        collection=collection, scope=subset, hybrid=True, vector_name="sparse", sparse_indices=embedding.sparse_indices, sparse_values=embedding.sparse_values, limit=limit
                    )
                )
        if hybrid:
            # Global fixed-k=2 RRF over both physical kinds. A sparse-only hit
            # has no fabricated dense score; the emitted score is the fusion.
            by_id, scores = {}, {}
            for ranking in (found, sparse_found):
                for rank, candidate in enumerate(sorted(ranking, key=lambda c: (-c.score, c.chunk_id)), start=1):
                    previous = by_id.get(candidate.chunk_id)
                    if previous and (previous.resource, previous.chunk_digest) != (candidate.resource, candidate.chunk_digest):
                        raise RetrievalRefused("hybrid_provenance_mismatch")
                    by_id[candidate.chunk_id] = candidate
                    scores[candidate.chunk_id] = scores.get(candidate.chunk_id, 0.0) + 1 / (2 + rank)
            found = [replace(candidate, score=scores[key]) for key, candidate in by_id.items()]
        seeds = sorted(found, key=lambda c: (-c.score, c.chunk_id))[:limit]
        if neighbors:
            # Expand only within the exact seed tuple; results remain metadata.
            seen = {c.chunk_id for c in seeds}
            for seed in list(seeds):
                adjacent = self._index.neighbors(seed=seed, scope=scope, hybrid=hybrid)
                for candidate in adjacent:
                    if candidate.chunk_id not in seen:
                        seeds.append(candidate)
                        seen.add(candidate.chunk_id)
        return tuple(seeds[:rerank_cap()])


def materialize_and_rerank(*, text_store, permit, manifest, scope, candidates, query, reranker, cache=None):
    """One text/rerank operation, including cache hits, always consumes a permit."""
    if not isinstance(manifest, PromptManifest) or not isinstance(query, str):
        raise RetrievalRefused("dependency_mismatch")
    # Refuse oversized manifests before text access. Silently dropping already
    # declared dependencies would change the authorization/cache contract.
    if len(candidates) > rerank_cap():
        raise RetrievalRefused('rerank_cap_exceeded')
    wanted = [candidate_dependency(c) for c in candidates]
    declared = [d for d in manifest.dependencies if d.kind in {"chunk", "neighbor"}]
    if len({c.chunk_id for c in candidates}) != len(candidates) or {(d.dependency_id, d.digest, tuple_tag(d.resource)) for d in wanted} != {
        (d.dependency_id, d.digest, tuple_tag(d.resource)) for d in declared
    }:
        raise RetrievalRefused("dependency_mismatch")
    question = next(d for d in manifest.dependencies if d.kind == "question")
    if hashlib.sha256(query.encode("utf-8")).hexdigest() != question.digest or reranker.model_digest != manifest.pins.reranker_digest:
        raise RetrievalRefused("dependency_mismatch")
    text = text_store.read(permit=permit, manifest=manifest, scope=scope)
    key = None
    scores = None
    if cache:
        key = cache.rerank_key(
            tenant=scope.site,
            owner=scope.owner_pseudonym,
            query=query,
            model_digest=reranker.model_digest,
            tokenizer_digest=reranker.tokenizer_digest,
            candidates=[(c.chunk_id, c.chunk_digest, tuple_tag(c.resource)) for c in candidates],
        )
        scores = cache.get(key)
    if scores is None:
        scores = tuple(reranker.score(query, [text[c.chunk_id].decode("utf-8") for c in candidates], priority="interactive"))
        if len(scores) != len(candidates) or any(type(s) not in {int, float} or not math.isfinite(s) for s in scores):
            raise RetrievalRefused("rerank_scores_invalid")
        if key:
            cache.put(key, scores)
    return text, scores


class RunnerRetrieval:
    """Called only after Dispatcher consumes its fresh native scope permit.

    The index returns metadata only. Text/rerank and generation each require
    separate checkpoints; no index result or numeric cache is an access grant.
    """
    def __init__(self, *, boundary, embeddings, reranker, min_dense_score=0.425, min_rerank_score=0.5):
        # Dense cosine is available before plaintext. Sigmoid reranker scores are
        # available only after the separate text-rerank authorization.
        if (any(type(value) not in {int, float} or not math.isfinite(value) for value in (min_dense_score, min_rerank_score))
                or not -1 <= min_dense_score <= 1 or not 0 <= min_rerank_score <= 1):
            raise RetrievalRefused('relevance_threshold_invalid')
        self.boundary, self.embeddings, self.reranker = boundary, embeddings, reranker
        self.min_dense_score, self.min_rerank_score = min_dense_score, min_rerank_score

    def search(self, *, question, scope):
        scope = checked_scope(scope)
        cap = rerank_cap()
        vector = self.embeddings.embed_texts([question], priority="interactive")[0]
        self.boundary.schema.vector(vector)
        found = []
        for kind in ("academic", "private"):
            resources = [resource for resource in scope.any_of if resource.kind == kind]
            if resources:
                subset = TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=resources)
                found.extend(self.boundary.search(collection=self.boundary.schema.collection(kind), scope=subset, dense=vector, limit=cap))
        relevant = [item for item in found if item.score >= self.min_dense_score]
        return [candidate_dependency(item) for item in sorted(relevant, key=lambda c: (-c.score, c.chunk_id))[:cap]]

    def rerank(self, *, question, texts):
        if len(texts) > rerank_cap():
            raise RetrievalRefused('rerank_cap_exceeded')
        ids = sorted(texts)
        scores = self.reranker.score(question, [texts[key].decode("utf-8") for key in ids], priority="interactive")
        if len(scores) != len(ids) or any(type(score) not in {int, float} or not math.isfinite(score) for score in scores):
            raise RetrievalRefused('rerank_scores_invalid')
        return [ids[index] for index in sorted(range(len(ids)), key=lambda index: (-scores[index], ids[index]))
                if scores[index] >= self.min_rerank_score]
