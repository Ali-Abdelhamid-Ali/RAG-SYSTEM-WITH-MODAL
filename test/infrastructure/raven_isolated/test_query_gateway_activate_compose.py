"""Static contracts for the explicit internal query-Gateway overlay."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
OVERLAY = (ROOT / "infrastructure/raven_isolated/query.gateway.activate.compose.yml").read_text(encoding="utf-8")


def test_query_gateway_is_internal_signed_and_has_no_host_publish() -> None:
    assert "raven-isolated-query-gateway:" in OVERLAY
    assert "ports:" not in OVERLAY
    assert "RAVEN_SERVICE_AUTH_AUTHORITY: raven-isolated-query-gateway:8000" in OVERLAY
    assert "raven-isolated-gateway-auth-keys:/run/service-auth:ro" in OVERLAY
    assert "RAVEN_ISOLATED_QUERY_MODAL_PROXY_TOKEN" in OVERLAY
    assert "RAVEN_ISOLATED_QUERY_MODEL_URL" in OVERLAY


def test_query_gateway_only_changes_query_and_native_generation_consumers() -> None:
    assert "RAVEN_LIBRARY_LOCAL_QUERY_ENABLED: \"true\"" in OVERLAY
    assert "RAVEN_LIBRARY_QUERY_MODEL_URL: http://raven-isolated-query-gateway:8000" in OVERLAY
    assert "MODEL_GATEWAY_URL: http://raven-isolated-query-gateway:8000" in OVERLAY
    assert "raven-library-worker:" not in OVERLAY
    assert "RAG_QUERY_RETRIEVAL_TIMEOUT_SECONDS: \"60\"" in OVERLAY
    assert "RAG_QUERY_END_TO_END_TIMEOUT_SECONDS: \"600\"" in OVERLAY
    assert "RAG_QUERY_LLM_TIMEOUT_SECONDS: \"600\"" in OVERLAY
    assert "RAG_QUERY_LEASE_SECONDS: \"720\"" in OVERLAY
    assert "RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS: \"30\"" in OVERLAY
    assert "RAG_QUERY_QDRANT_TIMEOUT_SECONDS: \"3\"" in OVERLAY
    assert "      QDRANT_TIMEOUT_SECONDS:" not in OVERLAY
    assert "RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS: \"600\"" in OVERLAY
    assert "RAVEN_JOB_GENERATION_LEASE_SECONDS: \"720\"" in OVERLAY
