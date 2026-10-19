"""Contracts for optional, narrow evaluation policy inputs."""

from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
POLICY = ROOT / "infrastructure/raven_isolated/evaluation.policy.compose.yml"


def test_evaluation_policy_mounts_only_calibration_inputs_read_only() -> None:
    service = yaml.safe_load(POLICY.read_text(encoding="utf-8"))["services"]["raven-library-evaluation"]
    mounts = service["volumes"]
    assert mounts == [
        "${RAVEN_ISOLATED_DENSE_CALIBRATION_FILE:?set only in the private policy runtime file}:/run/raven-library-policy/dense-calibration.json:ro",
        "${RAVEN_ISOLATED_DENSE_CALIBRATION_EVIDENCE_FILE:?set only in the private policy runtime file}:/run/raven-library-policy/dense-evidence.json:ro",
        "${RAVEN_ISOLATED_EVALUATION_POLICY_FILE:?set only in the private policy runtime file}:/run/evaluation/policy.json:ro",
    ]
    assert all("isolated-evaluation-output" not in mount for mount in mounts)


def test_evaluation_policy_uses_the_same_explicit_dense_and_rerank_gates() -> None:
    service = yaml.safe_load(POLICY.read_text(encoding="utf-8"))["services"]["raven-library-evaluation"]

    assert service["environment"] == {
        "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED": "${RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED:-false}",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_PATH": "/run/raven-library-policy/dense-calibration.json",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_EVIDENCE_PATH": "/run/raven-library-policy/dense-evidence.json",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256": "${RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256:-}",
        "RAVEN_LIBRARY_RERANK_ENABLED": "${RAVEN_LIBRARY_RERANK_ENABLED:-false}",
        "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS": "${RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS:-20}",
        "RAVEN_EVALUATION_POLICY_PATH": "/run/evaluation/policy.json",
    }
