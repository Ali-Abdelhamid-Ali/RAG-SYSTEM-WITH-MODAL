"""Bounded, process-local vector/score caches. Never stores text or answers."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
from collections import OrderedDict
from threading import RLock


class RetrievalCache:
    def __init__(self, *, hmac_key: bytes, ttl_seconds=900, capacity=1024, clock=time.monotonic):
        if len(hmac_key) < 32 or not 0 < ttl_seconds <= 900 or type(capacity) is not int or capacity < 1:
            raise ValueError("cache_configuration_invalid")
        self._key, self._ttl, self._capacity, self._clock = hmac_key, ttl_seconds, capacity, clock
        self._entries = OrderedDict()
        self._lock = RLock()

    def query_key(self, *, tenant, owner, query, model_digest, tokenizer_digest, normalization):
        if not all(isinstance(v, str) and v for v in (tenant, owner, query, model_digest, tokenizer_digest, normalization)):
            raise ValueError("cache_binding_required")
        query_mac = hmac.new(self._key, query.encode("utf-8"), hashlib.sha256).hexdigest()
        return self._hash(["query-vector", tenant, owner, query_mac, model_digest, tokenizer_digest, normalization])

    def rerank_key(self, *, tenant, owner, query, model_digest, tokenizer_digest, candidates):
        # Ordered ID/digest/tuple triples: same text in a different version or
        # placement cannot reuse a score under another source's authorization.
        base = self.query_key(tenant=tenant, owner=owner, query=query, model_digest=model_digest, tokenizer_digest=tokenizer_digest, normalization="rerank")
        return self._hash(["rerank", base, list(candidates)])

    def _hash(self, parts):
        raw = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
        return hmac.new(self._key, raw, hashlib.sha256).hexdigest()

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expiry, value = entry
            if self._clock() >= expiry:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return value

    def put(self, key, value):
        if not isinstance(value, tuple) or not value or any(type(x) not in {int, float} or not math.isfinite(x) for x in value):
            raise ValueError("cache_accepts_numeric_vectors_or_scores_only")
        with self._lock:
            self._entries[key] = (self._clock() + self._ttl, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def clear(self):
        with self._lock:
            self._entries.clear()
