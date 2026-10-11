"""Contracts for the opt-in local-query evaluation overlay."""

from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "infrastructure/raven_isolated/query.evaluation.activate.compose.yml"
HISTORICAL = ROOT / "infrastructure/raven_isolated/evaluation.compose.yml"


def test_query_evaluation_uses_the_same_signed_gateway_and_bounded_profile() -> None:
    service = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["services"]["raven-library-evaluation"]
    environment = service["environment"]

    assert environment["RAVEN_LIBRARY_LOCAL_QUERY_ENABLED"] == "true"
    assert environment["RAVEN_LIBRARY_QUERY_MODEL_URL"] == "http://raven-isolated-query-gateway:8000"
    assert environment["MODEL_GATEWAY_URL"] == "http://raven-isolated-query-gateway:8000"
    assert {key: environment[key] for key in (
        "RAG_QUERY_RETRIEVAL_TIMEOUT_SECONDS",
        "RAG_QUERY_END_TO_END_TIMEOUT_SECONDS",
        "RAG_QUERY_LLM_TIMEOUT_SECONDS",
        "RAG_QUERY_LEASE_SECONDS",
        "RAG_QUERY_MAX_NEW_TOKENS",
        "RAG_QUERY_QDRANT_TIMEOUT_SECONDS",
        "RAG_QUERY_RERANK_TOP_K_IN",
        "RAG_QUERY_RERANK_TOP_K_OUT",
    )} == {
        "RAG_QUERY_RETRIEVAL_TIMEOUT_SECONDS": "60",
        "RAG_QUERY_END_TO_END_TIMEOUT_SECONDS": "600",
        "RAG_QUERY_LLM_TIMEOUT_SECONDS": "600",
        "RAG_QUERY_LEASE_SECONDS": "720",
        "RAG_QUERY_MAX_NEW_TOKENS": "512",
        "RAG_QUERY_QDRANT_TIMEOUT_SECONDS": "3",
        "RAG_QUERY_RERANK_TOP_K_IN": "50",
        "RAG_QUERY_RERANK_TOP_K_OUT": "5",
    }
    assert {key: environment[key] for key in (
        "RAVEN_LIBRARY_HYBRID_ENABLED",
        "RAVEN_LIBRARY_RERANK_ENABLED",
        "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED",
        "RAVEN_LIBRARY_NEIGHBORS_ENABLED",
        "RAVEN_LIBRARY_DIVERSITY_ENABLED",
        "RAVEN_LIBRARY_QUERY_REWRITE_ENABLED",
        "RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS",
        "RAVEN_CHAT_MAX_NEW_TOKENS",
        "RAVEN_CHAT_LOCK_LEASE_SECONDS",
        "RAVEN_JOB_GENERATION_LEASE_SECONDS",
    )} == {
        "RAVEN_LIBRARY_HYBRID_ENABLED": "true",
        "RAVEN_LIBRARY_RERANK_ENABLED": "true",
        "RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS": "20",
        "RAVEN_LIBRARY_DENSE_CALIBRATION_ENABLED": "false",
        "RAVEN_LIBRARY_NEIGHBORS_ENABLED": "false",
        "RAVEN_LIBRARY_DIVERSITY_ENABLED": "false",
        "RAVEN_LIBRARY_QUERY_REWRITE_ENABLED": "false",
        "RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS": "600",
        "RAVEN_CHAT_MAX_NEW_TOKENS": "512",
        "RAVEN_CHAT_LOCK_LEASE_SECONDS": "720",
        "RAVEN_JOB_GENERATION_LEASE_SECONDS": "720",
    }
    assert service["depends_on"] == {"raven-isolated-query-gateway": {"condition": "service_healthy"}}


def test_query_evaluation_requires_matching_policy_parity_and_shared_budget_files() -> None:
    service = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["services"]["raven-library-evaluation"]
    environment = service["environment"]
    mounts = service["volumes"]

    assert environment["RAVEN_EVALUATION_POLICY_PATH"] == "/run/evaluation/policy.json"
    assert environment["RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_RECEIPT_PATH"] == "/run/query-policy/hybrid-parity.json"
    assert "RAVEN_ISOLATED_QUERY_HYBRID_PARITY_RECEIPT_SHA256" in environment[
        "RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256"
    ]
    assert environment["RAVEN_EVALUATION_BUDGET_PATH"] == "/run/evaluation-budget/l4-round2-answer-budget.json"
    assert mounts == [
        {
            "type": "bind",
            "source": "${RAVEN_ISOLATED_QUERY_EVALUATION_POLICY_FILE:?set the matching mode-0600 query policy receipt}",
            "target": "/run/evaluation/policy.json",
            "read_only": True,
            "bind": {"create_host_path": False},
        },
        {
            "type": "bind",
            "source": "${RAVEN_ISOLATED_QUERY_HYBRID_PARITY_RECEIPT_FILE:?set only after a fresh measured parity receipt}",
            "target": "/run/query-policy/hybrid-parity.json",
            "read_only": True,
            "bind": {"create_host_path": False},
        },
        "${RAVEN_ISOLATED_EVALUATION_BUDGET_DIR:?set an existing mode-0700 budget directory}:/run/evaluation-budget",
    ]
    assert ":/run/evaluation-budget/l4-round2-answer-budget.json" not in mounts[-1]
    assert "DENSE_CALIBRATION" not in repr(mounts)
    rendered = OVERLAY.read_text(encoding="utf-8")
    assert "RAVEN_ISOLATED_QUERY_MODEL_URL" not in rendered
    assert "RAVEN_ISOLATED_QUERY_MODAL_PROXY_TOKEN" not in rendered
    assert "RAVEN_ISOLATED_DENSE_CALIBRATION_FILE" not in rendered
    assert "RAVEN_ISOLATED_DENSE_CALIBRATION_EVIDENCE_FILE" not in rendered


def test_historical_evaluation_overlay_remains_free_of_the_local_query_profile() -> None:
    environment = yaml.safe_load(HISTORICAL.read_text(encoding="utf-8"))["services"]["raven-library-evaluation"]["environment"]
    assert "RAVEN_LIBRARY_LOCAL_QUERY_ENABLED" not in environment
    assert "RAVEN_LIBRARY_QUERY_MODEL_URL" not in environment
    assert "RAVEN_EVALUATION_BUDGET_PATH" not in environment
