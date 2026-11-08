"""``scr/stores/library/chunk_provenance.py``: the retained-manifest chunk validator.

Mirror of the provenance module (``test/inventory/non_rag_inventory.py``'s 1:1
rule).  ``test/scr/stores/embeddings/test_batching.py`` pins that the
validator's batch ceilings mirror the live chunker's exactly; this file pins
the validator's own accept/refuse behaviour for both recorded algorithms.
"""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json

import pytest

from scr.stores.documents.semantic_chunker import SemanticChunkPolicy
from scr.stores.library.chunk_provenance import ChunkSemanticMetadata, read_chunk_semantic_metadata
from scr.stores.library.contracts import LibraryConflict


def _fingerprint(chunking: dict) -> str:
    return sha256(json.dumps(chunking, sort_keys=True).encode()).hexdigest()


def _langchain(**policy_overrides) -> dict:
    return {
        "algorithm": "langchain-experimental-semantic-v1",
        "policy": {**asdict(SemanticChunkPolicy()), **policy_overrides},
        "post_semantic_hard_cap": "exact-token-v1",
        "langchain_experimental_version": "0.4.2",
        "embedding_revision": "embedding-rev",
        "tokenizer_revision": "tokenizer-rev",
    }


def _legacy(**policy_overrides) -> dict:
    policy = {
        "min_tokens": 50, "max_tokens": 700, "distance_threshold": 0.35, "window_sentences": 2,
        "batch_size": 8, "max_units": 5000, "max_characters": 2_000_000, "semantic": True,
        "timeout_seconds": 30,
    }
    return {
        "algorithm": "sentence-window-semantic-v2",
        "policy": {**policy, **policy_overrides},
        "embedding_revision": "embedding-rev",
        "tokenizer_revision": "tokenizer-rev",
    }


def _read(chunking: dict, *, token_count=10, reason=None, fingerprint=None):
    return read_chunk_semantic_metadata({
        "token_count": token_count, "boundary_reason": reason,
        "chunking": chunking, "chunking_fingerprint": fingerprint or _fingerprint(chunking),
    })


def test_a_manifest_without_semantic_provenance_reads_back_its_plain_fields() -> None:
    assert read_chunk_semantic_metadata(None) == ChunkSemanticMetadata()
    assert read_chunk_semantic_metadata({}) == ChunkSemanticMetadata()
    assert read_chunk_semantic_metadata({"token_count": 0, "boundary_reason": "heading"}) == ChunkSemanticMetadata(
        token_count=0, boundary_reason="heading",
    )


@pytest.mark.parametrize("values, message", [
    ({"token_count": -1}, "token count"),
    ({"token_count": 8_191}, "token count"),
    ({"token_count": True}, "token count"),
    ({"token_count": 1.0}, "token count"),
    ({"boundary_reason": "page_break"}, "boundary reason"),
    ({"chunking": {"algorithm": "x"}}, "provenance"),
    ({"chunking_fingerprint": "a" * 64}, "provenance"),
])
def test_plain_fields_and_half_present_provenance_are_refused(values: dict, message: str) -> None:
    with pytest.raises(LibraryConflict, match=message):
        read_chunk_semantic_metadata(values)


@pytest.mark.parametrize("build, reason", [(_langchain, "langchain_semantic"), (_legacy, "semantic_distance")])
def test_both_recorded_algorithms_are_accepted_and_returned_normalized(build, reason: str) -> None:
    chunking = build()
    result = _read(chunking, reason=reason)
    assert result.chunking == chunking
    assert result.chunking is not chunking
    assert result.chunking_fingerprint == _fingerprint(chunking)
    assert (result.token_count, result.boundary_reason) == (10, reason)


@pytest.mark.parametrize("build", [_langchain, _legacy])
def test_a_fingerprint_that_does_not_match_the_recorded_policy_is_refused(build) -> None:
    chunking = build()
    tampered = build(max_tokens=chunking["policy"]["max_tokens"] - 1)
    with pytest.raises(LibraryConflict, match="provenance"):
        _read(tampered, fingerprint=_fingerprint(chunking))
    for fingerprint in ("A" * 64, "a" * 63, "g" * 64):
        with pytest.raises(LibraryConflict, match="provenance"):
            _read(chunking, fingerprint=fingerprint)


def test_an_unknown_algorithm_or_an_extra_top_level_field_is_refused() -> None:
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "algorithm": "recursive-v1"})
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "unexpected": 1})
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "embedding_revision": ""})


def test_each_algorithm_accepts_only_its_own_boundary_reasons() -> None:
    with pytest.raises(LibraryConflict, match="boundary reason"):
        _read(_langchain(), reason="heading")
    with pytest.raises(LibraryConflict, match="boundary reason"):
        _read(_legacy(), reason="langchain_semantic")


@pytest.mark.parametrize("build", [_langchain, _legacy])
def test_a_chunk_larger_than_its_recorded_max_tokens_is_refused(build) -> None:
    chunking = build(max_tokens=100, min_tokens=10)
    assert _read(chunking, token_count=100).token_count == 100
    with pytest.raises(LibraryConflict, match="token count"):
        _read(chunking, token_count=101)


@pytest.mark.parametrize("overrides", [
    {"batch_size": 17},
    {"batch_size": 0},
    {"embedding_max_tokens": 8_193},
    {"buffer_size": 9},
    {"min_tokens_mode": "strict"},
    {"breakpoint_threshold_type": "percentile", "breakpoint_threshold_amount": 101},
    {"breakpoint_threshold_type": "standard_deviation", "breakpoint_threshold_amount": -0.1},
    {"breakpoint_threshold_type": "kmeans"},
    {"timeout_seconds": 0},
    {"timeout_seconds": float("inf")},
    {"max_tokens": 8_191},
    {"min_tokens": True},
])
def test_langchain_policy_bounds_are_enforced(overrides: dict) -> None:
    with pytest.raises(LibraryConflict, match="provenance"):
        _read(_langchain(**overrides))


def test_langchain_provenance_pins_the_hard_cap_and_package_version() -> None:
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "post_semantic_hard_cap": "approximate"})
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "langchain_experimental_version": "0.4.3"})


@pytest.mark.parametrize("overrides", [
    {"batch_size": 17},
    {"window_sentences": 5},
    {"distance_threshold": 2.5},
    {"distance_threshold": float("nan")},
    {"semantic": 1},
    {"timeout_seconds": 0},
    {"min_tokens": 800},
])
def test_legacy_policy_bounds_are_enforced(overrides: dict) -> None:
    with pytest.raises(LibraryConflict, match="provenance"):
        _read(_legacy(**overrides))


def test_the_retired_chunkers_widest_recorded_batch_still_reads_back() -> None:
    assert _read(_legacy(batch_size=16)).chunking["policy"]["batch_size"] == 16


def test_langchain_vocabularies_mirror_the_live_chunker_exactly() -> None:
    """F9: the validator must accept every reason and mode the chunker writes."""

    from scr.stores.documents import semantic_chunker
    from scr.stores.library import chunk_provenance

    assert chunk_provenance._LANGCHAIN_REASON == semantic_chunker.SEMANTIC_BOUNDARY_REASONS
    assert chunk_provenance._LANGCHAIN_MIN_TOKENS_MODES == frozenset(semantic_chunker.MIN_TOKENS_MODES)


@pytest.mark.parametrize("mode, reason", [
    ("merge", "whole_document"), ("merge", "min_tokens_merge"), ("advisory", "langchain_semantic"),
])
def test_merge_mode_manifests_are_read_back(mode: str, reason: str) -> None:
    metadata = _read(_langchain(min_tokens_mode=mode), reason=reason)
    assert metadata.boundary_reason == reason
    assert metadata.chunking["policy"]["min_tokens_mode"] == mode


def test_the_sentence_split_version_is_optional_but_closed() -> None:
    """B5: an old manifest (no ``sentence_split``) and a new one both read back."""
    old = _langchain()
    assert _read(old).chunking == old
    new = {**_langchain(), "sentence_split": "latin-arabic-v2"}
    assert _read(new).chunking == new
    with pytest.raises(LibraryConflict):
        _read({**_langchain(), "sentence_split": "unknown-v9"})
