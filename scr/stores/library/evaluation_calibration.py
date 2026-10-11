"""Load a reviewed dense-score threshold derived from development retrieval only.

The serving half of dense calibration: the policy object, the explicit opt-in
loader and the verification of a hash-pinned proposal against its exact
retrieval-only evidence.  It never changes serving configuration by itself,
does not inspect held-out rows, and refuses rank-fusion or incomplete data
because those scores are not comparable with raw dense cosine values.

The proposal itself is derived by the evaluation harness
(``scr.stores.library.evaluation.derive_development_dense_calibration``),
which owns the frozen dataset and raises its ``EvaluationContractError``.  The
proposal-format constants and the evidence digest below are this module's
public interface, so the producer and this verifier share one definition and
the retrieval slice no longer imports the answering slice (P4, 2026-10-06).
"""
from __future__ import annotations

from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
from typing import Any


__all__ = [
    "DENSE_CALIBRATION_ARTIFACT_VERSION",
    "DENSE_CALIBRATION_POLICY",
    "DENSE_CALIBRATION_SCORE_BASIS",
    "DenseCalibrationConfigurationError",
    "DenseCalibrationPolicy",
    "canonical_json_sha256",
    "load_enabled_dense_calibration_from_environment",
    "load_verified_dense_calibration",
]


DENSE_CALIBRATION_POLICY = "qdrant-v1"
DENSE_CALIBRATION_SCORE_BASIS = "raw_dense_cosine"
DENSE_CALIBRATION_ARTIFACT_VERSION = "ophthalmology-dense-calibration-v1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CALIBRATION_VERSION = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")


class DenseCalibrationConfigurationError(ValueError):
    """An explicitly enabled dense threshold lacks verified dev evidence."""


class DenseCalibrationPolicy:
    """A reviewed raw-dense cutoff, deliberately unusable for hybrid ranks."""

    __slots__ = ("min_score", "calibration_version")

    def __init__(self, *, min_score: float, calibration_version: str) -> None:
        self.min_score = min_score
        self.calibration_version = calibration_version


def load_enabled_dense_calibration_from_environment() -> DenseCalibrationPolicy | None:
    """Load a reviewed development threshold only after explicit opt-in.

    A disabled service reads no evaluation files and has no threshold.  An
    enabled service requires both a hash-pinned calibration proposal and the
    hash-pinned retrieval-only development artifact it was derived from.  This
    intentionally rejects RRF, sparse, and reranked artifacts: their score
    scale cannot reuse a dense cosine cutoff.
    """

    raw_enabled = os.getenv("RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED", "false").strip().lower()
    if raw_enabled in {"", "0", "false", "no", "off"}:
        return None
    if raw_enabled not in {"1", "true", "yes", "on"}:
        raise DenseCalibrationConfigurationError("RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED must be a boolean")
    calibration_path = _required_path("RAVEN_LIBRARY_DENSE_CALIBRATION_PATH")
    evidence_path = _required_path("RAVEN_LIBRARY_DENSE_CALIBRATION_EVIDENCE_PATH")
    expected = os.getenv("RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256", "").strip().lower()
    if _SHA256.fullmatch(expected) is None:
        raise DenseCalibrationConfigurationError("RAVEN_LIBRARY_DENSE_CALIBRATION_SHA256 must be a lowercase SHA-256")
    return load_verified_dense_calibration(
        calibration_path=calibration_path,
        expected_calibration_sha256=expected,
        evidence_path=evidence_path,
    )


def load_verified_dense_calibration(
    *, calibration_path: Path, expected_calibration_sha256: str, evidence_path: Path
) -> DenseCalibrationPolicy:
    """Validate the pinned proposal and its exact retrieval-only evidence."""

    if _SHA256.fullmatch(expected_calibration_sha256) is None:
        raise DenseCalibrationConfigurationError("dense calibration hash is invalid")
    calibration_bytes = _read_json_bytes(calibration_path, "dense calibration")
    if sha256(calibration_bytes).hexdigest() != expected_calibration_sha256:
        raise DenseCalibrationConfigurationError("dense calibration hash does not match the reviewed artifact")
    calibration = _parse_object(calibration_bytes, "dense calibration")
    evidence_hash = calibration.get("artifact_sha256")
    if not isinstance(evidence_hash, str) or _SHA256.fullmatch(evidence_hash) is None:
        raise DenseCalibrationConfigurationError("dense calibration evidence hash is invalid")
    evidence_bytes = _read_json_bytes(evidence_path, "dense calibration evidence")
    evidence = _parse_object(evidence_bytes, "dense calibration evidence")
    if canonical_json_sha256(evidence) != evidence_hash:
        raise DenseCalibrationConfigurationError("dense calibration evidence hash does not match")
    _validate_calibration(calibration, evidence)
    return DenseCalibrationPolicy(
        min_score=float(calibration["min_score"]),
        calibration_version=calibration["calibration_version"],
    )


def _required_path(name: str) -> Path:
    raw = os.getenv(name, "").strip()
    if not raw:
        raise DenseCalibrationConfigurationError(f"{name} is required when dense calibration is enabled")
    return Path(raw)


def _read_json_bytes(path: Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise DenseCalibrationConfigurationError(f"{label} is unavailable") from error


def _parse_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DenseCalibrationConfigurationError(f"{label} is invalid JSON") from error
    if not isinstance(value, dict):
        raise DenseCalibrationConfigurationError(f"{label} is invalid")
    return value


def canonical_json_sha256(value: dict[str, Any]) -> str:
    """Hash JSON semantics, matching the derivation input not its formatting.

    ``write_restricted_artifact`` intentionally emits indented, fsynced JSON.
    Calibration derives a semantic compact JSON digest, so this normalizes the
    loaded writer output before comparison while the proposal file itself is
    still byte-pinned by its explicit SHA-256 environment value.
    """

    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _validate_calibration(calibration: dict[str, Any], evidence: dict[str, Any]) -> None:
    if (
        calibration.get("calibration_artifact_version") != DENSE_CALIBRATION_ARTIFACT_VERSION
        or calibration.get("split") != "development"
        or calibration.get("collection_policy_version") != DENSE_CALIBRATION_POLICY
        or calibration.get("score_basis") != DENSE_CALIBRATION_SCORE_BASIS
        or evidence.get("mode") != "retrieval_only"
        or evidence.get("split") != "development"
        or evidence.get("collection_policy_version") != DENSE_CALIBRATION_POLICY
        or calibration.get("dataset_version") != evidence.get("dataset_version")
        or calibration.get("dataset_sha256") != evidence.get("dataset_sha256")
    ):
        raise DenseCalibrationConfigurationError("dense calibration is not applicable to this raw dense policy")
    version = calibration.get("calibration_version")
    if not isinstance(version, str) or _CALIBRATION_VERSION.fullmatch(version) is None:
        raise DenseCalibrationConfigurationError("dense calibration version is invalid")
    values = ("min_score", "lowest_grounded_top_score", "highest_out_of_scope_top_score")
    if any(
        not isinstance(calibration.get(field), (int, float))
        or isinstance(calibration.get(field), bool)
        or not isfinite(float(calibration[field]))
        or not -1.0 <= float(calibration[field]) <= 1.0
        for field in values
    ):
        raise DenseCalibrationConfigurationError("dense calibration scores are invalid")
    if not (
        float(calibration["highest_out_of_scope_top_score"])
        < float(calibration["min_score"])
        < float(calibration["lowest_grounded_top_score"])
    ):
        raise DenseCalibrationConfigurationError("dense calibration cutoff is not separated by development evidence")
    for field in ("grounded_cases", "out_of_scope_cases"):
        value = calibration.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise DenseCalibrationConfigurationError("dense calibration evidence counts are invalid")
