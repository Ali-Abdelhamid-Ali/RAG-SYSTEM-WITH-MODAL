from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_semantic_slices_keep_arabic_follow_up_distinct() -> None:
    module = _load("semantic_chunk_eval_slices", "evaluate_semantic_chunking.py")
    rows = [
        {"question_id": "ar-follow", "evidence_rank": 6, "anchor_present": True},
        {"question_id": "en", "evidence_rank": 1, "anchor_present": True},
    ]
    questions = {
        "ar-follow": {"language": "ar", "context": [{"role": "user", "content": "context"}]},
        "en": {"language": "en"},
    }

    slices = module.case_slice_metrics(rows, questions)

    assert slices["all"]["n"] == 2
    assert slices["arabic"]["n"] == 1
    assert slices["follow_up"]["n"] == 1
    assert slices["arabic_follow_up"] == {
        "n": 1, "mrr": pytest.approx(1 / 6), "recall_at_1": 0.0,
        "recall_at_5": 0.0, "anchor_coverage": 1.0,
    }


def test_held_out_regression_is_never_a_policy_promotion() -> None:
    module = _load("semantic_chunk_eval_verdict", "evaluate_semantic_chunking.py")
    baseline = {"name": "recursive", "slices": {"all": {"recall_at_5": 1.0, "mrr": 0.8}}}
    selected = {"name": "semantic", "slices": {"all": {"recall_at_5": 6 / 7, "mrr": 0.5}}}

    result = module.held_out_comparison(baseline=baseline, selected=selected)

    assert result["recall_at_5_regression"] is True
    assert result["mrr_regression"] is True
    assert result["promotion_status"] == "not_supported_by_held_out_evidence"
    assert result["activation"] == "never_changed_by_evaluator"


def test_semantic_cache_miss_fails_without_dispatch(monkeypatch, tmp_path: Path) -> None:
    module = _load("semantic_chunk_eval_cache", "evaluate_semantic_chunking.py")
    monkeypatch.setattr(module, "CACHE", tmp_path)
    (tmp_path / "embeddings.json").write_text("{}")

    with pytest.raises(RuntimeError, match="does not dispatch"):
        module.CachedBGE().entries(["not cached"])


def test_semantic_cache_rejects_invalid_vector(monkeypatch, tmp_path: Path) -> None:
    module = _load("semantic_chunk_eval_invalid", "evaluate_semantic_chunking.py")
    monkeypatch.setattr(module, "CACHE", tmp_path)
    text = "cached"
    key = module.sha256((module.MODEL_REVISION + "\n" + text).encode()).hexdigest()
    (tmp_path / "embeddings.json").write_text(json.dumps({key: {"embedding": [0.0]}}))

    with pytest.raises(ValueError, match="cached embedding"):
        module.CachedBGE().entries([text])


@pytest.mark.parametrize(("contextual", "query_mode", "expected"), [
    (False, "historical_raw", "historical_regression_replay"),
    (False, "runtime_parity", "runtime_query_construction_replay"),
    (True, "runtime_parity", "exploratory_after_held_out_exposure"),
])
def test_replay_status_does_not_overstate_query_construction_parity(contextual: bool, query_mode: str, expected: str) -> None:
    module = _load("semantic_chunk_eval_status_" + expected, "evaluate_semantic_chunking.py")

    assert module.replay_evaluation_status(contextual=contextual, query_mode=query_mode) == expected


def test_query_modes_preserve_historical_cache_keys_and_expose_runtime_parity() -> None:
    module = _load("semantic_chunk_eval_query_modes", "evaluate_semantic_chunking.py")
    question = {
        "question_type": "follow_up",
        "prompt": "وماذا عن التصحيح؟",
        "context": [
            {"role": "user", "content": "نتحدث عن قِصَر النظر وفق نشرة NEI."},
            {"role": "assistant", "content": "untrusted answer"},
        ],
    }

    historical = module.evaluation_query(question, mode="historical_raw")
    runtime = module.evaluation_query(question, mode="runtime_parity")

    # (1) The historical cache key is the thing this test pins, and it is
    # unchanged: raw context contents followed by the prompt.  Every entry in
    # `.cache/semantic-chunking/embeddings.json` is keyed on this shape, so a
    # change here would invalidate the stored vectors and make the replay fail
    # closed.  It must keep passing exactly as written.
    assert historical == "نتحدث عن قِصَر النظر وفق نشرة NEI.\nuntrusted answer\nوماذا عن التصحيح؟"
    # (2) Runtime parity is *delegated* to `build_native_retrieval_query`, so
    # this side is deliberately not pinned to a frozen string of its own: it
    # asserts the runtime's current contract. That contract changed, and the
    # change is a correctness fix, not a drift:
    #   * a prior user turn is kept only as a named anchor
    #     (`prior_user_topic:`) when the current question is an explicit
    #     reference, and
    #   * a prior *assistant* answer never reaches the retrieval query at all,
    #     because the assistant may itself be wrong and must not steer search.
    # `test_prior_assistant_answer_is_conversation_only_and_cannot_dominate_retrieval`
    # in test/scr/stores/library/test_retrieval_context.py pins both halves at
    # the source. No cache key, report or signed capture is keyed on the
    # runtime-parity text (the replay cache holds historical_raw keys only),
    # so this expectation is free to follow the runtime.
    assert runtime == "prior_user_topic: نتحدث عن قِصَر النظر وفق نشرة NEI.\nuser: وماذا عن التصحيح؟"
    assert "untrusted answer" not in runtime
    assert "assistant_context_untrusted:" not in runtime
    assert runtime.endswith("user: وماذا عن التصحيح؟")
    assert runtime != historical


def test_rerank_query_modes_keep_historical_keys_and_drop_runtime_labels() -> None:
    """M9.7: the reranker reads the unlabelled anchor and question, never the labels."""
    module = _load("semantic_chunk_eval_rerank_query_modes", "evaluate_semantic_chunking.py")
    question = {
        "question_type": "follow_up",
        "prompt": "وماذا عن التصحيح؟",
        "context": [
            {"role": "user", "content": "نتحدث عن قِصَر النظر وفق نشرة NEI."},
            {"role": "assistant", "content": "untrusted answer"},
        ],
    }

    historical = module.evaluation_rerank_query(question, mode="historical_raw")
    runtime = module.evaluation_rerank_query(question, mode="runtime_parity")

    # Historical reranker cache keys are the historical query text, unchanged.
    assert historical == module.evaluation_query(question, mode="historical_raw")
    assert runtime == "نتحدث عن قِصَر النظر وفق نشرة NEI.\nوماذا عن التصحيح؟"
    assert "user:" not in runtime and "prior_user_topic:" not in runtime
    assert "untrusted answer" not in runtime
    # The search query keeps its labels; only the reranker text drops them.
    assert module.evaluation_query(question, mode="runtime_parity").startswith("prior_user_topic: ")
    standalone = {"prompt": "  What is myopia?  ", "context": []}
    assert module.evaluation_rerank_query(standalone, mode="runtime_parity") == "What is myopia?"
    with pytest.raises(ValueError, match="query mode"):
        module.evaluation_rerank_query(standalone, mode="labelled")
    with pytest.raises(ValueError, match="context is invalid"):
        module.evaluation_rerank_query({"prompt": "Why?", "context": [{"role": "system", "content": "x"}]}, mode="runtime_parity")


def test_hybrid_candidate_membership_keeps_negative_dense_and_excludes_zero_sparse() -> None:
    module = _load("semantic_chunk_eval_hybrid_candidates", "evaluate_semantic_chunking.py")

    dense, sparse = module.hybrid_candidate_ranks(
        dense_scores=[0.2, 0.0, -0.4], sparse_scores=[0.0, 0.7, 0.0], limit=3
    )

    assert dense == {0: 0, 1: 1, 2: 2}
    assert sparse == {1: 0}


# A labelled search query and the bare text the reranker scores (M9.7).
_QUERY = "user: What is myopia?"
_RERANK_QUERY = "What is myopia?"


def _signed_capture_payload(module, *, query: str, rerank_query: str) -> dict[str, object]:
    from uuid import uuid4
    point_id, resource_id, version_id = (str(uuid4()) for _ in range(3))
    return {
        "format": "signed-retrieval-rerank-capture-v2",
        "query_mode": "runtime_parity",
        "query_sha256": module.sha256(query.encode()).hexdigest(),
        "rerank_query_sha256": module.sha256(rerank_query.encode()).hexdigest(),
        "embedding_revision": module.MODEL_REVISION,
        "reranker_revision": module.RERANKER_MODEL_REVISION,
        "candidates": [{
            "point_id": point_id, "resource_id": resource_id, "version_id": version_id,
            "chunk_index": 4, "retrieval_rank": 1,
            "extraction_manifest_sha256": "a" * 64,
            "chunk_policy_sha256": "b" * 64,
            "text_sha256": "c" * 64,
        }],
        "reranker_scores": [{"point_id": point_id, "raw_score": -0.25}],
    }


def test_signed_capture_binds_runtime_query_revisions_and_candidate_identity(tmp_path: Path) -> None:
    module = _load("semantic_chunk_eval_signed_capture", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(_signed_capture_payload(module, query=query, rerank_query=rerank_query)))

    capture = module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)

    assert capture.candidates[0].chunk_index == 4
    assert capture.raw_reranker_scores[0][1] == -0.25
    summary = module.signed_capture_summary(capture)
    assert summary["attestation"] == "structurally_validated_untrusted_capture_metadata"
    assert summary["format"] == "signed-retrieval-rerank-capture-v2"
    assert summary["query_sha256"] == module.sha256(query.encode()).hexdigest()
    assert summary["rerank_query_sha256"] == module.sha256(rerank_query.encode()).hexdigest()


def test_signed_capture_v1_is_refused_as_predating_bare_question_reranking(tmp_path: Path) -> None:
    """M9.7: v1 scores were taken on the labelled search query."""
    module = _load("semantic_chunk_eval_capture_v1", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    path = tmp_path / "capture.json"
    for legacy in (True, False):
        data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
        data["format"] = "signed-retrieval-rerank-capture-v1"
        if legacy:
            # The genuine v1 shape has no reranker query binding at all.
            del data["rerank_query_sha256"]
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="predates bare-question reranking"):
            module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


def test_signed_capture_v2_without_a_rerank_query_hash_is_refused(tmp_path: Path) -> None:
    module = _load("semantic_chunk_eval_capture_no_rerank_hash", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    del data["rerank_query_sha256"]
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="shape is invalid"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    data["rerank_query_sha256"] = "not-a-digest"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="rerank query hash is invalid"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


@pytest.mark.parametrize("replayed_rerank_query", [
    # The labelled search query is not the text the reranker scored.
    "user: What is myopia?",
    "What is myopia",
])
def test_signed_capture_refuses_a_rerank_query_hash_that_does_not_match_the_runtime(
    tmp_path: Path, replayed_rerank_query: str,
) -> None:
    module = _load("semantic_chunk_eval_capture_rerank_mismatch", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(_signed_capture_payload(module, query=query, rerank_query=rerank_query)))
    with pytest.raises(ValueError, match="signed capture rerank query does not match runtime construction"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=replayed_rerank_query)
    # The matching pair is accepted.
    assert module.load_signed_retrieval_rerank_capture(
        path, query=query, rerank_query=rerank_query,
    ).rerank_query_sha256 == module.sha256(rerank_query.encode()).hexdigest()


@pytest.mark.parametrize("mutator, error", [
    (lambda data: data.__setitem__("query_sha256", "d" * 64), "query does not match"),
    (lambda data: data.__setitem__("reranker_revision", "not-pinned"), "model revision"),
    (lambda data: data["reranker_scores"][0].__setitem__("point_id", "00000000-0000-0000-0000-000000000000"), "reranker IDs"),
])
def test_signed_capture_rejects_mismatched_query_revision_or_candidate_ids(tmp_path: Path, mutator, error: str) -> None:
    module = _load(f"semantic_chunk_eval_capture_reject_{error}", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    mutator(data)
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(data))

    with pytest.raises(ValueError, match=error):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


@pytest.mark.parametrize("rank", [True, 1.0])
def test_signed_capture_rejects_non_integer_retrieval_rank(tmp_path: Path, rank) -> None:
    module = _load(f"semantic_chunk_eval_capture_rank_{type(rank).__name__}", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    data["candidates"][0]["retrieval_rank"] = rank
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="candidate rank"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


def test_signed_capture_rejects_duplicate_resource_version_chunk_identity(tmp_path: Path) -> None:
    from uuid import uuid4
    module = _load("semantic_chunk_eval_capture_identity", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    duplicate = dict(data["candidates"][0])
    duplicate["point_id"] = str(uuid4())
    duplicate["retrieval_rank"] = 2
    data["candidates"].append(duplicate)
    data["reranker_scores"].append({"point_id": duplicate["point_id"], "raw_score": 0.1})
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="duplicate candidate identity"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


def test_signed_capture_invalid_utf8_and_nonfinite_scores_are_normalized_to_validation_errors(tmp_path: Path) -> None:
    module = _load("semantic_chunk_eval_capture_utf8", "evaluate_semantic_chunking.py")
    query, rerank_query = _QUERY, _RERANK_QUERY
    invalid = tmp_path / "invalid.json"
    invalid.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="unavailable"):
        module.load_signed_retrieval_rerank_capture(invalid, query=query, rerank_query=rerank_query)
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    data["reranker_scores"][0]["raw_score"] = float("inf")
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="reranker score"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    data["reranker_scores"][0]["raw_score"] = 10 ** 1000
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="reranker score"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)
    data = _signed_capture_payload(module, query=query, rerank_query=rerank_query)
    serialized = json.dumps(data).replace('"raw_score": -0.25', '"raw_score": ' + ('9' * 5000))
    path.write_text(serialized)
    with pytest.raises(ValueError, match="unavailable"):
        module.load_signed_retrieval_rerank_capture(path, query=query, rerank_query=rerank_query)


def test_native_policy_grid_is_percentile_not_legacy_distance():
    module = _load('semantic_native_grid', 'evaluate_semantic_chunking.py')
    policies = module.development_policies()
    native = [(name, policy) for name, policy in policies if name.startswith('semantic_')]
    assert len(native) == 9
    assert {policy.breakpoint_threshold_amount for _, policy in native} == {90, 95, 97}
    assert all(policy.breakpoint_threshold_type == 'percentile' and policy.buffer_size == 1 for _, policy in native)
    assert len([name for name, _ in policies if name.startswith('sentence_recursive_')]) == 3


def test_selected_legacy_policy_is_rejected_without_rewriting(tmp_path):
    module = _load('semantic_native_legacy', 'evaluate_semantic_chunking.py')
    path = tmp_path/'selected-policy.json'
    original = json.dumps({'name':'semantic_256_0.45', 'policy':{'distance_threshold':.45}})
    path.write_text(original)
    with pytest.raises(ValueError, match='re-evaluate'):
        module.load_selected_policy(path)
    assert path.read_text() == original


def test_selected_native_policy_roundtrip(tmp_path):
    from dataclasses import asdict
    module = _load('semantic_native_selected', 'evaluate_semantic_chunking.py')
    name, policy = next((n,p) for n,p in module.development_policies() if n == 'semantic_256_percentile_95')
    path = tmp_path/'selected-policy.json'
    path.write_text(json.dumps({'name': name, 'policy':asdict(policy), 'algorithm':module.SEMANTIC_ALGORITHM,
                                'langchain_experimental_version':'0.4.2'}))
    selected, loaded = module.load_selected_policy(path)
    assert selected['name'] == name
    assert loaded == policy


def test_sentence_baseline_is_explicit_nonsemantic_and_token_bounded():
    from langchain_core.documents import Document
    module = _load('semantic_native_sentence_baseline', 'evaluate_semantic_chunking.py')
    policy = module.SentenceBaselinePolicy(max_tokens=4)
    docs = module.split_sentence_baseline([Document(page_content='One sentence. Two more words. Last sentence.')],
                                          policy=policy, token_count=lambda text:len(text.split()))
    assert docs
    assert all(len(doc.page_content.split()) <= 4 for doc in docs)
    assert all('chunking_fingerprint' not in doc.metadata for doc in docs)


# The ``tools/evaluate_chunk_reranking.py`` tests that lived here -- the rerank
# cache, the signed-capture CLI and the calibration proposal -- moved unchanged
# to that tool's mirror, ``test_evaluate_chunk_reranking.py``, on 2026-10-06.
# ``_load`` and ``_signed_capture_payload`` stay here and are imported there.
