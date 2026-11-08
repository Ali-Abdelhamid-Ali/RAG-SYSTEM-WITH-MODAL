"""Static contracts for the opt-in hybrid query policy overlay."""

from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
OVERLAY = (ROOT / "infrastructure/raven_isolated/query.hybrid.policy.activate.compose.yml").read_text(encoding="utf-8")


def test_hybrid_policy_requires_a_fresh_read_only_parity_receipt() -> None:
    service = yaml.safe_load(OVERLAY)["services"]["raven-isolated-api"]
    mount = service["volumes"][0]
    assert 'RAVEN_LIBRARY_HYBRID_ENABLED: "true"' in OVERLAY
    assert "RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_RECEIPT_PATH: /run/query-policy/hybrid-parity.json" in OVERLAY
    assert "RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256:" in OVERLAY
    assert "RAVEN_ISOLATED_QUERY_HYBRID_PARITY_RECEIPT_FILE" in OVERLAY
    assert mount == {
        "type": "bind",
        "source": "${RAVEN_ISOLATED_QUERY_HYBRID_PARITY_RECEIPT_FILE:?set only after a fresh measured parity receipt}",
        "target": "/run/query-policy/hybrid-parity.json",
        "read_only": True,
        "bind": {"create_host_path": False},
    }


def test_hybrid_policy_does_not_apply_dense_calibration_or_change_indexing() -> None:
    assert 'RAVEN_LIBRARY_RERANK_ENABLED: "true"' in OVERLAY
    assert 'RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS: "20"' in OVERLAY
    # The dense calibration went with the dense-v1 profile (release track D1).
    assert "RAVEN_LIBRARY_DENSE_CALIBRATION" not in OVERLAY
    # M13 T18: the retrieval cycle replaces the retired neighbour gate, which
    # refuses when true and is therefore not set.
    assert 'RAVEN_LIBRARY_RERANK_CANDIDATES: "20"' in OVERLAY
    # Owner decision (2026-11-02): keep (5) and seeds (= keep) are the code
    # default, the single source, so the overlay does not pin them.
    assert "RAVEN_LIBRARY_RERANK_KEEP" not in OVERLAY
    assert "RAVEN_LIBRARY_NEIGHBOR_SEEDS" not in OVERLAY
    assert 'RAVEN_LIBRARY_NEIGHBORS_ENABLED:' not in OVERLAY
    assert 'RAVEN_LIBRARY_DIVERSITY_ENABLED: "false"' in OVERLAY
    assert "RAVEN_LIBRARY_QUERY_REWRITE" not in OVERLAY  # retired 2026-11-02
    assert "RAVEN_LIBRARY_DENSE_CALIBRATION_PATH" not in OVERLAY
    assert "raven-library-worker:" not in OVERLAY
