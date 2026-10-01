"""Environment-only configuration for the production gateway."""

from dataclasses import dataclass, field
import math
import os
from urllib.parse import urlparse


def _positive_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _positive_int(name: str, default: str) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


@dataclass(frozen=True)
class GatewaySettings:
    """Validated settings. URLs and Modal credentials never leave the gateway."""

    api_key: str = field(repr=False)
    modal_proxy_token: str = field(repr=False)
    medmo_url: str
    embedding_url: str
    reranker_url: str
    request_timeout_seconds: float = 660.0
    connect_timeout_seconds: float = 10.0
    max_request_bytes: int = 10 * 1024 * 1024
    max_inflight_requests: int = 32
    max_inflight_chat: int = 4
    max_inflight_embedding: int = 16
    max_inflight_rerank: int = 16
    rate_limit_requests_per_minute: int = 120
    cold_start_retry_budget_seconds: float = 300.0
    cold_start_retry_max_attempts: int = 24
    medmo_readiness_ttl_seconds: float = 15.0
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    service_auth_mode: str = "development"
    environment: str = "development"
    service_auth_site: str | None = None

    @classmethod
    def from_env(cls) -> "GatewaySettings":
        # GATEWAY_API_KEYS permits overlap during key rotation. The singular name
        # remains supported for local development and existing deployments.
        legacy_key = os.getenv("GATEWAY_API_KEY", "").strip()
        keys = tuple(key.strip() for key in os.getenv("GATEWAY_API_KEYS", "").split(",") if key.strip())
        if not keys and legacy_key:
            keys = (legacy_key,)
        if len(keys) > 4 or len(set(keys)) != len(keys) or any(not _service_key(key) for key in keys):
            raise ValueError("Gateway API keys must be 32..512 printable ASCII characters and unique")
        settings = cls(
            api_key=legacy_key or (keys[0] if keys else ""),
            api_keys=keys,
            modal_proxy_token=os.getenv("MODAL_PROXY_TOKEN", "").strip(),
            medmo_url=os.getenv("MEDMO_SERVER_URL", "").strip().rstrip("/"),
            embedding_url=os.getenv("BGE_SERVER_URL", "").strip().rstrip("/"),
            reranker_url=os.getenv("RERANKER_SERVER_URL", "").strip().rstrip("/"),
            request_timeout_seconds=_positive_float("GATEWAY_REQUEST_TIMEOUT_SECONDS", "660"),
            connect_timeout_seconds=_positive_float("GATEWAY_CONNECT_TIMEOUT_SECONDS", "10"),
            max_request_bytes=_positive_int("GATEWAY_MAX_REQUEST_BYTES", str(10 * 1024 * 1024)),
            max_inflight_requests=_positive_int("GATEWAY_MAX_INFLIGHT_REQUESTS", "32"),
            max_inflight_chat=_positive_int("GATEWAY_MAX_INFLIGHT_CHAT", "4"),
            max_inflight_embedding=_positive_int("GATEWAY_MAX_INFLIGHT_EMBEDDING", "16"),
            max_inflight_rerank=_positive_int("GATEWAY_MAX_INFLIGHT_RERANK", "16"),
            rate_limit_requests_per_minute=_positive_int("GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE", "120"),
            cold_start_retry_budget_seconds=_positive_float("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", "300"),
            cold_start_retry_max_attempts=_positive_int("GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS", "24"),
            medmo_readiness_ttl_seconds=_positive_float("GATEWAY_MEDMO_READINESS_TTL_SECONDS", "15"),
            service_auth_mode=os.getenv("GATEWAY_SERVICE_AUTH_MODE", "development").strip().lower(),
            environment=os.getenv("GATEWAY_ENVIRONMENT", "development").strip().lower(),
            service_auth_site=os.getenv("GATEWAY_SERVICE_AUTH_SITE", "").strip() or None,
        )
        if not settings.api_keys:
            raise ValueError("GATEWAY_API_KEY or GATEWAY_API_KEYS is required")
        if not settings.modal_proxy_token:
            raise ValueError("MODAL_PROXY_TOKEN is required")
        for name, url in (("MEDMO_SERVER_URL", settings.medmo_url), ("BGE_SERVER_URL", settings.embedding_url), ("RERANKER_SERVER_URL", settings.reranker_url)):
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
                raise ValueError(f"{name} must be a base HTTPS URL")
        if settings.service_auth_mode not in {"development", "signed"}:
            raise ValueError("GATEWAY_SERVICE_AUTH_MODE must be development or signed")
        if settings.environment not in {"development", "isolated", "production"}:
            raise ValueError("GATEWAY_ENVIRONMENT is invalid")
        if settings.service_auth_mode == "development" and settings.environment != "development":
            raise ValueError("development Gateway service auth is limited to development")
        if settings.service_auth_mode == "signed" and not settings.service_auth_site:
            raise ValueError("GATEWAY_SERVICE_AUTH_SITE is required in signed mode")
        return settings


def _service_key(value: str) -> bool:
    """Keep key comparison safe and keyrings bounded before requests arrive."""
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 512
        and value.isascii()
        and all("!" <= character <= "~" for character in value)
    )
