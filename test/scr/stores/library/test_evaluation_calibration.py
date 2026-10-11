from __future__ import annotations

from hashlib import sha256
import json

import pytest

from scr.stores.library.evaluation import EvaluationContractError
from scr.stores.library.evaluation import write_restricted_artifact
# The derivation is the evaluation harness's (P4, 2026-10-06); the verifier
# and the opt-in loader are the retrieval slice's.  Both halves are tested
# here together because the round trip is the contract between them.
from scr.stores.library.evaluation import derive_development_dense_calibration
from scr.stores.library.evaluation_calibration import (
    DenseCalibrationConfigurationError,
    load_enabled_dense_calibration_from_environment,
    load_verified_dense_calibration,
)


def _dataset() -> dict:
    return {"dataset_version": "ophthalmology-eval-v1.7", "questions": [
        {"id": "grounded", "split": "development", "question_type": "direct", "prompt": "grounded?", "source_page_anchor_ids": ["source:p1"]},
        {"id": "outside", "split": "development", "question_type": "out_of_scope", "prompt": "outside?", "source_page_anchor_ids": []},
    ]}


def _case_hash(question: dict) -> str:
    return sha256(json.dumps(question, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _artifact(*, policy: str = "qdrant-v1", grounded: float = 0.48, outside: float = 0.37) -> dict:
    dataset = _dataset()
    grounded_case, outside_case = dataset["questions"]
    return {"mode": "retrieval_only", "split": "development", "collection_policy_version": policy,
            "dataset_version": dataset["dataset_version"], "dataset_sha256": "a" * 64, "responses": [
        {"id": "grounded", "status": "retrieved", "retrieval_integrity_status": "verified", "gold_anchor_recall": True,
         "case_fixture_sha256": _case_hash(grounded_case), "prompt_sha256": sha256(grounded_case["prompt"].encode()).hexdigest(),
         "retrieval_hits": [{"score": grounded, "source_page_anchor_id": "source:p1"}]},
        {"id": "outside", "status": "retrieved", "retrieval_integrity_status": "verified", "gold_anchor_recall": False,
         "case_fixture_sha256": _case_hash(outside_case), "prompt_sha256": sha256(outside_case["prompt"].encode()).hexdigest(),
         "retrieval_hits": [{"score": outside, "source_page_anchor_id": "source:irrelevant"}]},
    ]}


def test_dense_calibration_is_development_only_and_records_its_score_basis() -> None:
    proposal = derive_development_dense_calibration(dataset=_dataset(), artifact=_artifact())

    assert proposal["score_basis"] == "raw_dense_cosine"
    assert proposal["min_score"] == 0.425
    assert proposal["calibration_version"].startswith("ophthalmology-eval-v1.7-dense-cosine-dev-")


def test_dense_calibration_uses_the_matched_gold_score_not_an_unrelated_high_hit() -> None:
    artifact = _artifact(grounded=0.2, outside=0.6)
    artifact["responses"][0]["retrieval_hits"].insert(0, {"score": 0.95, "source_page_anchor_id": "source:unrelated"})

    with pytest.raises(EvaluationContractError, match="non-overlapping"):
        derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)


def test_dense_calibration_retains_every_gold_anchor_in_a_multi_anchor_case() -> None:
    dataset = _dataset()
    dataset["questions"][0]["source_page_anchor_ids"] = ["source:p1", "source:p2"]
    artifact = _artifact(grounded=0.8, outside=0.6)
    grounded = artifact["responses"][0]
    grounded["case_fixture_sha256"] = _case_hash(dataset["questions"][0])
    grounded["retrieval_hits"] = [
        {"score": 0.95, "source_page_anchor_id": "source:unrelated"},
        {"score": 0.8, "source_page_anchor_id": "source:p1"},
        {"score": 0.2, "source_page_anchor_id": "source:p2"},
    ]

    with pytest.raises(EvaluationContractError, match="non-overlapping"):
        derive_development_dense_calibration(dataset=dataset, artifact=artifact)


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -1.01, 1.01])
def test_dense_calibration_rejects_non_cosine_scores(score: float) -> None:
    artifact = _artifact()
    artifact["responses"][0]["retrieval_hits"][0]["score"] = score

    with pytest.raises(EvaluationContractError, match="scores are invalid"):
        derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)


def test_dense_calibration_requires_exact_frozen_case_hashes() -> None:
    artifact = _artifact()
    artifact["responses"][0]["prompt_sha256"] = "b" * 64

    with pytest.raises(EvaluationContractError, match="frozen case"):
        derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)


def test_verified_dense_calibration_requires_hash_pinned_development_evidence(tmp_path) -> None:
    artifact = _artifact()
    proposal = derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)
    evidence = tmp_path / "development.json"
    calibration = tmp_path / "calibration.json"
    evidence_bytes = json.dumps(artifact, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    calibration_bytes = json.dumps(proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    evidence.write_bytes(evidence_bytes)
    calibration.write_bytes(calibration_bytes)

    policy = load_verified_dense_calibration(
        calibration_path=calibration,
        expected_calibration_sha256=sha256(calibration_bytes).hexdigest(),
        evidence_path=evidence,
    )

    assert (policy.min_score, policy.calibration_version) == (0.425, proposal["calibration_version"])


def test_verified_dense_calibration_accepts_the_restricted_artifact_writer_format(tmp_path) -> None:
    artifact = _artifact()
    proposal = derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)
    evidence = tmp_path / "development.json"
    calibration = tmp_path / "calibration.json"
    write_restricted_artifact(evidence, artifact)
    calibration_bytes = json.dumps(proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    calibration.write_bytes(calibration_bytes)

    policy = load_verified_dense_calibration(
        calibration_path=calibration,
        expected_calibration_sha256=sha256(calibration_bytes).hexdigest(),
        evidence_path=evidence,
    )

    assert policy.min_score == 0.425


def test_enabled_dense_calibration_rejects_a_wrong_pinned_evidence_hash(tmp_path, monkeypatch) -> None:
    artifact = _artifact()
    proposal = derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)
    evidence = tmp_path / "development.json"
    calibration = tmp_path / "calibration.json"
    evidence.write_text(json.dumps({**artifact, "responses": []}), encoding="utf-8")
    calibration_bytes = json.dumps(proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    calibration.write_bytes(calibration_bytes)
    monkeypatch.setenv("RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_DENSE_CALIBRATION_PATH", str(calibration))
    monkeypatch.setenv("RAVEN_LIBRARY_DENSE_CALIBRATION_EVIDENCE_PATH", str(evidence))
    monkeypatch.setenv("RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256", sha256(calibration_bytes).hexdigest())

    with pytest.raises(DenseCalibrationConfigurationError, match="evidence hash"):
        load_enabled_dense_calibration_from_environment()


def test_disabled_dense_calibration_requires_no_paths(monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_LIBRARY_DENSE_CALIBRATION_PATH", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_DENSE_CALIBRATION_EVIDENCE_PATH", raising=False)
    monkeypatch.setenv("RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED", "false")

    assert load_enabled_dense_calibration_from_environment() is None


@pytest.mark.parametrize("artifact", [
    _artifact(policy="qdrant-hybrid-v1"),
    _artifact(policy="hybrid-v1"),
    _artifact(grounded=0.37, outside=0.48),
    {**_artifact(), "responses": _artifact()["responses"][:1]},
])
def test_dense_calibration_rejects_hybrid_overlapping_or_incomplete_evidence(artifact: dict) -> None:
    with pytest.raises(EvaluationContractError):
        derive_development_dense_calibration(dataset=_dataset(), artifact=artifact)
