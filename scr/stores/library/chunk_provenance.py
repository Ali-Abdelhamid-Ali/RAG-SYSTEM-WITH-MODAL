"""Allowlisted semantic-chunk provenance retained with library manifests."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from typing import Mapping

from .contracts import LibraryConflict

# A retained manifest must validate against the same ceiling its producer
# enforces, or widening the producer silently makes its own output unreadable.
# That is exactly what happened here: this validator pinned the LangChain
# policy's batch width at 8 while ``SemanticChunkPolicy`` moved to the declared
# hybrid ceiling, so the pipeline rejected a manifest it had just written.
#
# These two are therefore a MIRROR of ``scr.stores.embeddings.batching``, not a
# second declaration -- the same arrangement that module already uses for the
# hybrid route's limits, and for the same reason: the
# constant cannot be imported here.  ``scr.prompt_budget`` imports
# ``scr.stores.library.contracts``, so importing ``batching`` (which imports
# ``prompt_budget``) from anywhere under ``scr/stores/library`` closes a cycle
# through this package's ``__init__``.  A repository test asserts the mirror is
# exact, so drift fails a test instead of rejecting a fresh manifest.
#
# Widening is backward-compatible: every manifest already on disk records 8,
# which is still inside the wider bound.
_MAX_LANGCHAIN_BATCH_SIZE = 16
_MAX_LANGCHAIN_EMBEDDING_TOKENS = 8_192

# The retired custom sentence-window chunker's widest recorded batch. Unlike
# the two above this is a fact about manifests already written rather than a
# live ceiling, so it is pinned on its own terms: lowering the live ceiling
# must never retroactively invalidate a retained manifest whose producer no
# longer exists.
_RETAINED_LEGACY_MAX_BATCH_SIZE = 16

_LEGACY_POLICY_FIELDS = frozenset({"min_tokens", "max_tokens", "distance_threshold", "window_sentences", "batch_size", "max_units", "max_characters", "semantic", "timeout_seconds"})
_LANGCHAIN_POLICY_FIELDS = frozenset({"min_tokens", "min_tokens_mode", "max_tokens", "breakpoint_threshold_type", "breakpoint_threshold_amount", "buffer_size", "batch_size", "max_units", "embedding_max_tokens", "max_characters", "timeout_seconds"})
_LEGACY_REASON = frozenset({"token_cap", "heading", "semantic_distance", "document_end"})
# A MIRROR of ``scr.stores.documents.semantic_chunker`` ``SEMANTIC_BOUNDARY_REASONS``
# and ``MIN_TOKENS_MODES`` (that module imports ``batching``, so the cycle above
# applies); ``test_chunk_provenance`` asserts both mirrors are exact.  Since F9
# (2026-11-05) a short document is one ``whole_document`` chunk and a group
# under ``min_tokens`` is joined to its neighbour (``min_tokens_merge``).
# ``advisory`` stays valid for every manifest written before.
_LANGCHAIN_REASON = frozenset({"token_cap", "langchain_semantic", "whole_document", "min_tokens_merge"})
_LANGCHAIN_MIN_TOKENS_MODES = frozenset({"advisory", "merge"})


@dataclass(frozen=True, slots=True)
class ChunkSemanticMetadata:
    token_count: int | None = None
    boundary_reason: str | None = None
    chunking: dict[str, object] | None = None
    chunking_fingerprint: str | None = None


def read_chunk_semantic_metadata(values: object) -> ChunkSemanticMetadata:
    values = values if isinstance(values, Mapping) else {}
    token_count, boundary_reason = values.get("token_count"), values.get("boundary_reason")
    chunking, fingerprint = values.get("chunking"), values.get("chunking_fingerprint")
    if token_count is not None and (isinstance(token_count, bool) or not isinstance(token_count, int) or not 0 <= token_count <= 8_190):
        raise LibraryConflict("library chunk token count is invalid")
    if chunking is None and fingerprint is None:
        if boundary_reason is not None and (not isinstance(boundary_reason, str) or boundary_reason not in _LEGACY_REASON | _LANGCHAIN_REASON):
            raise LibraryConflict("library chunk boundary reason is invalid")
        return ChunkSemanticMetadata(token_count=token_count, boundary_reason=boundary_reason)
    if not isinstance(chunking, Mapping) or not isinstance(fingerprint, str):
        raise LibraryConflict("library chunking provenance is invalid")
    algorithm = chunking.get("algorithm")
    if algorithm == "sentence-window-semantic-v2":
        normalized = _validate_legacy(chunking, fingerprint, token_count, boundary_reason)
    elif algorithm == "langchain-experimental-semantic-v1":
        normalized = _validate_langchain(chunking, fingerprint, token_count, boundary_reason)
    else:
        raise LibraryConflict("library chunking provenance is invalid")
    return ChunkSemanticMetadata(token_count=token_count, boundary_reason=boundary_reason, chunking=normalized, chunking_fingerprint=fingerprint)


def _validate_common(chunking: Mapping[str, object], fingerprint: str, fields: frozenset[str]) -> dict[str, object]:
    if set(chunking) != fields or len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        raise LibraryConflict("library chunking provenance is invalid")
    for key in ("embedding_revision", "tokenizer_revision"):
        value = chunking.get(key)
        if not isinstance(value, str) or not value or len(value) > 255:
            raise LibraryConflict("library chunking provenance is invalid")
    policy = chunking.get("policy")
    if not isinstance(policy, Mapping):
        raise LibraryConflict("library chunking provenance is invalid")
    normalized = {key: chunking[key] for key in fields}
    normalized["policy"] = dict(policy)
    if sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest() != fingerprint:
        raise LibraryConflict("library chunking provenance is invalid")
    return normalized


def _validate_legacy(chunking: Mapping[str, object], fingerprint: str, token_count: object, reason: object) -> dict[str, object]:
    normalized = _validate_common(chunking, fingerprint, frozenset({"algorithm", "policy", "embedding_revision", "tokenizer_revision"}))
    policy = normalized["policy"]
    if not isinstance(policy, dict) or set(policy) != _LEGACY_POLICY_FIELDS:
        raise LibraryConflict("library chunking provenance is invalid")
    integers = ("min_tokens", "max_tokens", "window_sentences", "batch_size", "max_units", "max_characters")
    if any(isinstance(policy[key], bool) or not isinstance(policy[key], int) or policy[key] < 1 for key in integers):
        raise LibraryConflict("library chunking provenance is invalid")
    if (not isinstance(policy["semantic"], bool) or isinstance(policy["distance_threshold"], bool) or not isinstance(policy["distance_threshold"], (int, float)) or isinstance(policy["timeout_seconds"], bool) or not isinstance(policy["timeout_seconds"], (int, float)) or not isfinite(float(policy["distance_threshold"])) or not isfinite(float(policy["timeout_seconds"]))):
        raise LibraryConflict("library chunking provenance is invalid")
    if not 0 < policy["min_tokens"] <= policy["max_tokens"] <= 8_190 or not 1 <= policy["window_sentences"] <= 4 or not 1 <= policy["batch_size"] <= _RETAINED_LEGACY_MAX_BATCH_SIZE or not 0 <= float(policy["distance_threshold"]) <= 2 or not float(policy["timeout_seconds"]) > 0:
        raise LibraryConflict("library chunking provenance is invalid")
    if reason is not None and (not isinstance(reason, str) or reason not in _LEGACY_REASON):
        raise LibraryConflict("library chunk boundary reason is invalid")
    if token_count is not None and token_count > policy["max_tokens"]:
        raise LibraryConflict("library chunk token count is invalid")
    return normalized


#: B5: the recorded sentence-split versions (``semantic_chunker.SENTENCE_SPLIT_VERSION``).
#: Plan 2026-11-19 (4.3): ``latin-arabic-lists-v3`` never ends a sentence on a list marker.
_SENTENCE_SPLIT_VERSIONS = frozenset({"latin-arabic-v2", "latin-arabic-lists-v3"})


def _validate_langchain(chunking: Mapping[str, object], fingerprint: str, token_count: object, reason: object) -> dict[str, object]:
    fields = {"algorithm", "policy", "post_semantic_hard_cap", "langchain_experimental_version", "embedding_revision", "tokenizer_revision"}
    if "pre_semantic_window_cap" in chunking:
        if chunking["pre_semantic_window_cap"] != "word-boundary-window-v1":
            raise LibraryConflict("library chunking provenance is invalid")
        fields.add("pre_semantic_window_cap")
    if "sentence_split" in chunking:
        # B5: optional; a manifest without it was split on ``.?!`` only.
        if chunking["sentence_split"] not in _SENTENCE_SPLIT_VERSIONS:
            raise LibraryConflict("library chunking provenance is invalid")
        fields.add("sentence_split")
    normalized = _validate_common(chunking, fingerprint, frozenset(fields))
    policy = normalized["policy"]
    if not isinstance(policy, dict) or set(policy) != _LANGCHAIN_POLICY_FIELDS:
        raise LibraryConflict("library chunking provenance is invalid")
    if normalized["post_semantic_hard_cap"] != "exact-token-v1":
        raise LibraryConflict("library chunking provenance is invalid")
    package = normalized["langchain_experimental_version"]
    if not isinstance(package, str) or package != "0.4.2":
        raise LibraryConflict("library chunking provenance is invalid")
    if policy["min_tokens_mode"] not in _LANGCHAIN_MIN_TOKENS_MODES:
        raise LibraryConflict("library chunking provenance is invalid")
    integers = ("min_tokens", "max_tokens", "batch_size", "max_units", "embedding_max_tokens", "max_characters")
    if any(isinstance(policy[key], bool) or not isinstance(policy[key], int) or policy[key] < 1 for key in integers) or isinstance(policy["buffer_size"], bool) or not isinstance(policy["buffer_size"], int):
        raise LibraryConflict("library chunking provenance is invalid")
    amount, timeout = policy["breakpoint_threshold_amount"], policy["timeout_seconds"]
    if (policy["breakpoint_threshold_type"] not in {"percentile", "standard_deviation", "interquartile", "gradient"} or isinstance(amount, bool) or not isinstance(amount, (int, float)) or not isfinite(float(amount)) or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not isfinite(float(timeout))):
        raise LibraryConflict("library chunking provenance is invalid")
    if (policy["breakpoint_threshold_type"] in {"percentile", "gradient"} and not 0 <= float(amount) <= 100) or (policy["breakpoint_threshold_type"] in {"standard_deviation", "interquartile"} and float(amount) < 0) or not 0 < policy["min_tokens"] <= policy["max_tokens"] <= 8_190 or not 0 <= policy["buffer_size"] <= 8 or not 1 <= policy["batch_size"] <= _MAX_LANGCHAIN_BATCH_SIZE or not 1 <= policy["embedding_max_tokens"] <= _MAX_LANGCHAIN_EMBEDDING_TOKENS or not float(timeout) > 0:
        raise LibraryConflict("library chunking provenance is invalid")
    if reason is not None and (not isinstance(reason, str) or reason not in _LANGCHAIN_REASON):
        raise LibraryConflict("library chunk boundary reason is invalid")
    if token_count is not None and token_count > policy["max_tokens"]:
        raise LibraryConflict("library chunk token count is invalid")
    return normalized
