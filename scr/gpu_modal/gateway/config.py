"""Environment-only configuration for the production gateway.

Admission is planned per **upstream pool**, not per route
---------------------------------------------------------
A route (chat, embedding, rerank, hybrid) is only a name for a request shape.
What runs out is the upstream process behind it.  In Phase 1 the query
overlay points all four URL variables at one L4 running SGLang, BGE-M3 and the
reranker in one process, so per-route budgets partitioned nothing: ingestion
could hold 16 + 16 slots on the GPU chat depends on while chat held 4.

``plan_admission`` therefore groups routes by their **resolved upstream**
(normalised scheme, host, port and base path).  Routes whose URLs are
identical share one admission budget automatically, whatever the operator
calls them.  Splitting embedding and reranking onto a separate GPU in Phase 2
is a change to ``BGE_SERVER_URL`` / ``RERANKER_SERVER_URL`` /
``HYBRID_BGE_SERVER_URL`` only -- zero application code changes -- and
``test_pools.py`` proves it by changing nothing but configuration.

A pool's label is the ``+``-joined sorted set of its routes (for example
``chat+embedding+hybrid+rerank``).  It is URL-free, drawn from a closed
vocabulary of at most fifteen values, and is what metrics, ``/readyz`` and
``GATEWAY_POOL_OVERRIDES`` name.  An override that names a pool which does not
exist refuses startup, so a topology change cannot silently orphan a capacity
decision written for the previous topology.

Replicas: per-replica budgets derived from one global number
------------------------------------------------------------
Admission state is per process.  Two replicas that each admitted the global
budget would put twice the intended load on the one GPU.  Every admission
budget below is therefore declared **globally** and divided here by
``GATEWAY_REPLICAS``, rounding in the direction that can never exceed it::

    capacity_per_replica  = floor(GATEWAY_POOL_MAX_INFLIGHT / replicas)
    reserve_per_replica   = ceil(GATEWAY_POOL_INTERACTIVE_RESERVE / replicas)
    batch_per_replica     = capacity_per_replica - reserve_per_replica
    route_ceiling_replica = floor(GATEWAY_MAX_INFLIGHT_<ROUTE> / replicas)
    rate_per_replica      = floor(GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE / replicas)
    rate_reserve_replica  = ceil(GATEWAY_RATE_LIMIT_INTERACTIVE_RESERVE_PER_MINUTE / replicas)

so that, summed over replicas, admitted work <= the global capacity, batch
work <= global capacity - global reserve, and the interactive headroom >= the
global reserve.  The compose files feed ``GATEWAY_REPLICAS`` and
``deploy.replicas`` from the *same* variable so the divisor and the real
replica count cannot drift; ``docker compose --scale`` bypasses that and must
not be used.  A shared Redis budget was rejected: see ``docs/env-contract.md``
section 5.22a for the reasoning.

Boolean coercion is mirrored, not imported
------------------------------------------
``scr/gpu_modal/**`` may import exactly two monolith modules, so
``scr/shared/env_flags.py`` is mirrored byte-for-byte below and
``test/scr/gpu_modal/gateway/test_config.py`` *parses* that file to prove the
mirror exact (the pattern of ``scr/gpu_modal/config.py``, deleted 2026-10-06).
"""

import ipaddress
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from scr.gpu_modal.manifest import load_manifest

from .retrieval_policy import cloud_configuration

# The model client permits one image of at most 10 MiB. Base64 plus the small
# OpenAI-compatible JSON envelope stays below this hard 14 MiB transport cap.
MAX_CHAT_IMAGE_BYTES = 10 * 1024 * 1024
# This is the deployed MedMO Qwen3-VL processor maximum from its immutable
# ``preprocessor_config.json``.  Keeping the Gateway at the same decoded-pixel
# ceiling lets the native worker reserve visual context from that processor
# contract instead of guessing from compressed image bytes.
MAX_CHAT_IMAGE_PIXELS = 1_638_400
# Mirrors Qwen's ``smart_resize`` guard. A compressed, narrow image can fit
# the pixel cap yet still be rejected by the processor for its aspect ratio.
MAX_CHAT_IMAGE_ASPECT_RATIO = 200
MAX_CHAT_IMAGE_REQUEST_BYTES = 256 * 1024

#: Mirrors ``scr/shared/env_flags.py``'s ``TRUE_VALUES``/``FALSE_VALUES``
#: byte-for-byte, after ``strip().lower()``.
STRICT_TRUE_VALUES = frozenset({"true"})
STRICT_FALSE_VALUES = frozenset({"false"})

# --- closed vocabularies ---------------------------------------------------
ROUTE_CHAT = "chat"
ROUTE_EMBEDDING = "embedding"
ROUTE_RERANK = "rerank"
ROUTE_HYBRID = "hybrid"
ROUTES = (ROUTE_CHAT, ROUTE_EMBEDDING, ROUTE_HYBRID, ROUTE_RERANK)

#: The application declares its class with this one header.  Absent means
#: ``interactive`` (backward compatible); any other value is a 400.
PRIORITY_HEADER = "X-RAG-Priority"
PRIORITY_INTERACTIVE = "interactive"
PRIORITY_BATCH = "batch"
PRIORITY_CLASSES = (PRIORITY_INTERACTIVE, PRIORITY_BATCH)

#: The only fallback that exists.  The others are named so a configuration
#: that asks for them fails loudly with the reason, instead of being accepted
#: and silently behaving like ``graceful_error``.
FALLBACK_GRACEFUL_ERROR = "graceful_error"
ENABLED_FALLBACK_POLICIES = frozenset({FALLBACK_GRACEFUL_ERROR})
UNAVAILABLE_FALLBACK_POLICIES = {
    "smaller_model": "no second, smaller model is deployed",
    "external_api": "no external model API is approved or configured",
    "cached_answer": "no answer cache exists",
}

READINESS_PATHS = frozenset({"/health", "/readyz"})
MAX_REPLICAS = 16
MAX_POOL_QUEUE_WAIT_SECONDS = 5.0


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


def _bounded_float(name: str, default: str, *, minimum: float, maximum: float, minimum_inclusive: bool = True) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value > maximum or (value < minimum if minimum_inclusive else value <= minimum):
        bound = f"[{minimum}, {maximum}]" if minimum_inclusive else f"({minimum}, {maximum}]"
        raise ValueError(f"{name} must be finite and within {bound}")
    return value


def _minimum_int(name: str, default: str, *, minimum: int) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _non_negative_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be zero or positive")
    return value


def _strict_boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in STRICT_TRUE_VALUES:
        return True
    if normalized in STRICT_FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be exactly 'true' or 'false'")


@dataclass(frozen=True)
class GatewaySettings:
    """Validated settings. URLs and Modal credentials never leave the gateway."""

    api_key: str = field(repr=False)
    modal_proxy_token: str = field(repr=False)
    medmo_url: str = field(repr=False)
    embedding_url: str = field(repr=False)
    reranker_url: str = field(repr=False)
    generation_mode: str = "strict"
    generation_temperature: float = 0.0
    generation_top_p: float = 1.0
    generation_top_k: int = -1
    wake_enabled: bool = False
    reranker_backend: str = 'local'
    embedding_backend: str = 'local'
    # The co-resident query service's ``/health`` proves only that its HTTP
    # process is alive; its ``/readyz`` requires SGLang, BGE-M3 and the
    # reranker loaded.  ``/readyz`` is therefore the default.  ``/health``
    # stays accepted for a standalone MedMO deployment that has no ``/readyz``.
    medmo_readiness_path: str = "/readyz"
    hybrid_embedding_url: str = field(default="", repr=False)
    request_timeout_seconds: float = 660.0
    connect_timeout_seconds: float = 10.0
    max_request_bytes: int = 256 * 1024
    max_chat_image_request_bytes: int = MAX_CHAT_IMAGE_REQUEST_BYTES
    # Per *process*: bounds this gateway's own sockets and memory.  It is not
    # a GPU budget and is not divided by replicas; the pools below are.
    max_inflight_requests: int = 32
    # Per-route ceilings *inside* the route's pool, declared globally.  They
    # stop long generations from occupying every slot of a shared pool -- the
    # embedding a student's search needs precedes the generation, so chat may
    # never take the whole pool.  A ceiling above its pool's capacity is inert.
    # Chat 6 is the ADR-0001 section 2.4 upper bound (bf16 KV, 8,064 tokens).
    max_inflight_chat: int = 4
    max_inflight_embedding: int = 8
    max_inflight_rerank: int = 8
    rate_limit_requests_per_minute: int = 120
    # What actually bounds a cold-start retry sequence
    # -----------------------------------------------
    # ``app.py`` sleeps ``min(2 ** (attempt - 1), 16, remaining)`` between
    # attempts, so the wait accumulates 1, 2, 4, 8, 16, 16, ... seconds. At the
    # 300 s default budget that reaches 287 s of pure waiting before attempt 22
    # and exhausts the budget during it, with **zero** upstream latency
    # counted. Attempts 23 and 24 are therefore unreachable: the budget is the
    # real ceiling and 24 overstates it.
    #
    # The ceiling is left at 24 deliberately. The nearest cold-start
    # observations on this stack are 70.610 s and 160,791 ms, neither measured
    # for this purpose; cumulative backoff first passes 160.791 s between
    # attempt 14 (159 s) and attempt 15 (175 s). Any ceiling at or below 14
    # would turn that exact observed cold start into a student-visible failure,
    # and 15..17 would leave only 9..29 % headroom on a sample of two. The
    # exposure that made a low ceiling look attractive was the *accounting*,
    # not the attempt count: ``app.py``'s two-charge policy now commits at most
    # two allocation units per logical operation however many attempts run, so
    # lowering this buys bounded waiting, not bounded spend.
    cold_start_retry_budget_seconds: float = 300.0
    cold_start_retry_max_attempts: int = 24
    medmo_readiness_ttl_seconds: float = 15.0
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    service_auth_mode: str = "development"
    environment: str = "development"
    service_auth_site: str | None = None
    # --- upstream pools, priority classes and replicas ---------------------
    replicas: int = 1
    pool_max_inflight: int = 8
    pool_interactive_reserve: int = 4
    #: ``((label, capacity, reserve), ...)`` -- global numbers for named pools.
    pool_overrides: tuple[tuple[str, int, int], ...] = ()
    pool_queue_max_waiters: int = 16
    pool_queue_wait_seconds: float = 0.05
    batch_retry_after_seconds: int = 5
    rate_limit_interactive_reserve_per_minute: int = 30
    # --- circuit breaker, per upstream pool, per process ---------------------
    breaker_failure_threshold: int = 5
    breaker_open_seconds: float = 30.0
    breaker_half_open_max_probes: int = 1
    breaker_close_successes: int = 1
    fallback_policy: str = FALLBACK_GRACEFUL_ERROR
    # --- readiness ------------------------------------------------------------
    #: Readiness path for a pool that does *not* contain chat.  The standalone
    #: BGE and reranker services expose only ``/health``, served after their
    #: model object is loaded; a co-resident query service would use ``/readyz``.
    retrieval_readiness_path: str = "/health"
    #: Whether a plain ``GET /readyz`` probes the upstream pools.  Off by
    #: default: a probe can wake a scale-to-zero Modal container, so a
    #: healthcheck or poller must never do it implicitly.  Wake-on-open asks
    #: explicitly with ``GET /readyz?probe=upstream`` (``app.py``), which
    #: probes whatever this says, still bounded by ``readyz_cache_seconds``.
    readyz_probe_upstreams: bool = False
    readyz_cache_seconds: float = 10.0
    readyz_probe_timeout_seconds: float = 5.0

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
        mode = os.getenv('GATEWAY_GENERATION_MODE', 'strict').strip().lower()
        if mode not in {'strict', 'disabled'}:
            raise ValueError('GATEWAY_GENERATION_MODE must be strict or disabled')
        manifest = load_manifest()
        reranker_backend = os.getenv('GATEWAY_RERANK_BACKEND', 'local')
        embedding_backend = os.getenv('GATEWAY_EMBEDDING_BACKEND', 'local')
        cloud = {}
        if 'modal' in {reranker_backend, embedding_backend}:
            cloud = cloud_configuration()['cloud']
        settings = cls(
            generation_mode=mode,
            generation_temperature=_bounded_float("GATEWAY_GENERATION_TEMPERATURE", "0.0", minimum=0.0, maximum=2.0),
            generation_top_p=_bounded_float("GATEWAY_GENERATION_TOP_P", "1.0", minimum=0.0, maximum=1.0, minimum_inclusive=False),
            generation_top_k=_minimum_int("GATEWAY_GENERATION_TOP_K", "-1", minimum=-1),
            reranker_backend=reranker_backend,
            embedding_backend=embedding_backend,
            api_key=legacy_key or (keys[0] if keys else ""),
            api_keys=keys,
            modal_proxy_token=_proxy_token() if mode == 'strict' else '',
            medmo_url=os.getenv("MEDMO_SERVER_URL", manifest.modal_url),
            embedding_url=cloud['embedding_url'] if embedding_backend == 'modal' else os.getenv("LOCAL_RETRIEVAL_URL", os.getenv("BGE_SERVER_URL", "")).strip().rstrip("/"),
            reranker_url=cloud['reranker_url'] if reranker_backend == 'modal' else os.getenv("LOCAL_RETRIEVAL_URL", os.getenv("RERANKER_SERVER_URL", "")).strip().rstrip("/"),
            wake_enabled=_strict_boolean("GATEWAY_WAKE_ENABLED", False),
            medmo_readiness_path=os.getenv("GATEWAY_MEDMO_READINESS_PATH", "/readyz").strip(),
            hybrid_embedding_url='' if embedding_backend == 'modal' else os.getenv("LOCAL_RETRIEVAL_URL", os.getenv("HYBRID_BGE_SERVER_URL", "")).strip().rstrip("/"),
            request_timeout_seconds=_positive_float("GATEWAY_REQUEST_TIMEOUT_SECONDS", "660"),
            connect_timeout_seconds=_positive_float("GATEWAY_CONNECT_TIMEOUT_SECONDS", "10"),
            max_request_bytes=_positive_int("GATEWAY_MAX_REQUEST_BYTES", str(256 * 1024)),
            max_chat_image_request_bytes=_positive_int(
                "GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES", str(MAX_CHAT_IMAGE_REQUEST_BYTES)
            ),
            max_inflight_requests=_positive_int("GATEWAY_MAX_INFLIGHT_REQUESTS", "32"),
            max_inflight_chat=_positive_int("GATEWAY_MAX_INFLIGHT_CHAT", str(manifest.max_containers * manifest.max_concurrency)),
            max_inflight_embedding=_positive_int("GATEWAY_MAX_INFLIGHT_EMBEDDING", "8"),
            max_inflight_rerank=_positive_int("GATEWAY_MAX_INFLIGHT_RERANK", "8"),
            rate_limit_requests_per_minute=_positive_int("GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE", "120"),
            cold_start_retry_budget_seconds=_positive_float("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", "300"),
            cold_start_retry_max_attempts=_positive_int("GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS", "24"),
            medmo_readiness_ttl_seconds=_positive_float("GATEWAY_MEDMO_READINESS_TTL_SECONDS", "15"),
            service_auth_mode=os.getenv("GATEWAY_SERVICE_AUTH_MODE", "development").strip().lower(),
            environment=os.getenv("GATEWAY_ENVIRONMENT", "development").strip().lower(),
            service_auth_site=os.getenv("GATEWAY_SERVICE_AUTH_SITE", "").strip() or None,
            replicas=_positive_int("GATEWAY_REPLICAS", "1"),
            pool_max_inflight=_positive_int("GATEWAY_POOL_MAX_INFLIGHT", "8"),
            pool_interactive_reserve=_positive_int("GATEWAY_POOL_INTERACTIVE_RESERVE", "4"),
            pool_overrides=parse_pool_overrides(os.getenv("GATEWAY_POOL_OVERRIDES", "")),
            pool_queue_max_waiters=_positive_int("GATEWAY_POOL_QUEUE_MAX_WAITERS", "16"),
            pool_queue_wait_seconds=_non_negative_float("GATEWAY_POOL_QUEUE_WAIT_SECONDS", "0.05"),
            batch_retry_after_seconds=_positive_int("GATEWAY_BATCH_RETRY_AFTER_SECONDS", "5"),
            rate_limit_interactive_reserve_per_minute=_positive_int(
                "GATEWAY_RATE_LIMIT_INTERACTIVE_RESERVE_PER_MINUTE", "30"
            ),
            breaker_failure_threshold=_positive_int("GATEWAY_BREAKER_FAILURE_THRESHOLD", "5"),
            breaker_open_seconds=_positive_float("GATEWAY_BREAKER_OPEN_SECONDS", "30"),
            breaker_half_open_max_probes=_positive_int("GATEWAY_BREAKER_HALF_OPEN_MAX_PROBES", "1"),
            breaker_close_successes=_positive_int("GATEWAY_BREAKER_CLOSE_SUCCESSES", "1"),
            fallback_policy=os.getenv("GATEWAY_FALLBACK_POLICY", FALLBACK_GRACEFUL_ERROR).strip().lower(),
            retrieval_readiness_path=os.getenv("GATEWAY_RETRIEVAL_READINESS_PATH", "/health").strip(),
            readyz_probe_upstreams=_strict_boolean("GATEWAY_READYZ_PROBE_UPSTREAMS", False),
            readyz_cache_seconds=_positive_float("GATEWAY_READYZ_CACHE_SECONDS", "10"),
            readyz_probe_timeout_seconds=_positive_float("GATEWAY_READYZ_PROBE_TIMEOUT_SECONDS", "5"),
        )
        # RFC 9421 authenticates every signed request with a purpose-bound key
        # and durable replay protection. The development bearer key is unused.
        if not settings.api_keys and settings.service_auth_mode != 'signed':
            raise ValueError("GATEWAY_API_KEY or GATEWAY_API_KEYS is required")
        if not settings.max_request_bytes <= settings.max_chat_image_request_bytes <= MAX_CHAT_IMAGE_REQUEST_BYTES:
            raise ValueError("GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES must be within the bounded chat image envelope")
        if settings.generation_mode == 'strict' and not settings.modal_proxy_token:
            raise ValueError("MODAL_PROXY_TOKEN is required")
        if settings.medmo_readiness_path not in READINESS_PATHS:
            raise ValueError("GATEWAY_MEDMO_READINESS_PATH must be /health or /readyz")
        if settings.service_auth_mode not in {"development", "signed"}:
            raise ValueError("GATEWAY_SERVICE_AUTH_MODE must be development or signed")
        if settings.environment not in {"development", "isolated", "production"}:
            raise ValueError("GATEWAY_ENVIRONMENT is invalid")
        if settings.service_auth_mode == "development" and settings.environment != "development":
            raise ValueError("development Gateway service auth is limited to development")
        if settings.service_auth_mode == "signed" and not settings.service_auth_site:
            raise ValueError("GATEWAY_SERVICE_AUTH_SITE is required in signed mode")
        # Every admission, breaker, fallback and readiness rule is validated
        # here as well as at app startup, so a bad deployment fails before it
        # can accept a request.
        plan_admission(settings)
        if mode == 'strict':
            manifest.require_ready()
        settings.validate_egress()
        return settings

    def validate_egress(self) -> None:
        manifest = load_manifest()
        if self.generation_mode not in {'strict', 'disabled'}:
            raise ValueError('GATEWAY_GENERATION_MODE must be strict or disabled')
        if self.generation_mode == 'strict':
            manifest.require_ready()
            if self.medmo_url != manifest.modal_url:
                raise ValueError('MEDMO_SERVER_URL must equal the manifest Modal URL')
        if self.reranker_backend not in {'local', 'modal'} or self.embedding_backend not in {'local', 'modal'}:
            raise ValueError('gateway retrieval backends must be local or modal')
        for name, url in (('BGE_SERVER_URL', self.embedding_url), ('RERANKER_SERVER_URL', self.reranker_url),
                          ('HYBRID_BGE_SERVER_URL', self.hybrid_embedding_url)):
            if not url and name == 'HYBRID_BGE_SERVER_URL':
                continue
            role = 'reranker' if name == 'RERANKER_SERVER_URL' else 'embedding'
            backend = self.reranker_backend if role == 'reranker' else self.embedding_backend
            if backend == 'modal':
                if self.service_auth_mode != 'signed' or self.generation_mode != 'strict':
                    raise ValueError('cloud retrieval requires signed production approval')
                if url != cloud_configuration()['cloud'].get(role + '_url'):
                    raise ValueError('unapproved retrieval cloud destination')
                continue
            parsed = urlparse(url)
            # Local retrieval is private host3 traffic; never a Modal/public fallback.
            try:
                local = ipaddress.ip_address(parsed.hostname or '').is_private
                local = local and not ipaddress.ip_address(parsed.hostname or '').is_unspecified
            except ValueError:
                local = parsed.hostname in {'localhost', 'retrieval', 'local-retrieval'}
            if (parsed.scheme not in {'http', 'https'} or not local or parsed.username or parsed.password
                    or parsed.query or parsed.fragment or parsed.path not in {'', '/'}):
                raise ValueError(f'{name} must point to the configured local retrieval service')
        if self.max_request_bytes > manifest.request_bytes or self.max_chat_image_request_bytes > manifest.request_bytes:
            raise ValueError('request budget exceeds manifest 256KiB limit')

    def request_body_limit(self, *, method: str, path: str) -> int:
        """Return the only route-specific larger signed envelope."""

        if method == "POST" and path == "/v1/chat/completions":
            return self.max_chat_image_request_bytes
        return self.max_request_bytes

    def route_upstreams(self) -> dict[str, str]:
        """Return ``route -> upstream base URL`` for every enabled route."""

        routes = {
            ROUTE_EMBEDDING: self.embedding_url,
            ROUTE_RERANK: self.reranker_url,
        }
        if self.generation_mode == 'strict':
            routes[ROUTE_CHAT] = self.medmo_url
        if self.hybrid_embedding_url:
            routes[ROUTE_HYBRID] = self.hybrid_embedding_url
        return routes

    def route_ceiling(self, route: str) -> int:
        """Global per-route ceiling inside its pool. Hybrid shares embedding's value."""

        return {
            ROUTE_CHAT: self.max_inflight_chat,
            ROUTE_EMBEDDING: self.max_inflight_embedding,
            ROUTE_HYBRID: self.max_inflight_embedding,
            ROUTE_RERANK: self.max_inflight_rerank,
        }[route]


@dataclass(frozen=True)
class PoolPlan:
    """One upstream admission budget, already divided for this replica."""

    label: str
    upstream: str = field(repr=False)
    routes: tuple[str, ...]
    readiness_path: str
    global_capacity: int
    global_interactive_reserve: int
    capacity: int
    interactive_reserve: int
    route_ceilings: tuple[tuple[str, int], ...]

    @property
    def batch_ceiling(self) -> int:
        """Batch is admitted only while total in-flight is below this."""

        return self.capacity - self.interactive_reserve


@dataclass(frozen=True)
class AdmissionPlan:
    """Everything per-process admission needs, derived from global numbers."""

    replicas: int
    pools: tuple[PoolPlan, ...]
    route_pool: tuple[tuple[str, str], ...]
    rate_limit_per_minute: int
    rate_limit_interactive_reserve: int


def upstream_identity(url: str) -> tuple[str, str, int, str]:
    """Normalise a base URL to the identity two routes must share to share a pool.

    Scheme and host compare case-insensitively, an explicit default port equals
    an implicit one, and a trailing slash is not a different service.
    """

    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, (parsed.hostname or "").lower(), port, parsed.path.rstrip("/")


def pool_label(routes: tuple[str, ...] | list[str] | set[str]) -> str:
    return "+".join(sorted(routes))


def parse_pool_overrides(raw: str) -> tuple[tuple[str, int, int], ...]:
    """Parse ``label=capacity/reserve,...`` with global (not per-replica) numbers."""

    overrides: list[tuple[str, int, int]] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        label, separator, numbers = item.partition("=")
        capacity_text, slash, reserve_text = numbers.partition("/")
        if not separator or not slash or not capacity_text.isdecimal() or not reserve_text.isdecimal():
            raise ValueError("GATEWAY_POOL_OVERRIDES entries must be label=capacity/reserve")
        members = [member.strip() for member in label.split("+")]
        if not members or any(member not in ROUTES for member in members) or len(set(members)) != len(members):
            raise ValueError("GATEWAY_POOL_OVERRIDES labels must be '+'-joined route names")
        canonical = pool_label(members)
        if any(existing == canonical for existing, _, _ in overrides):
            raise ValueError("GATEWAY_POOL_OVERRIDES names a pool twice")
        overrides.append((canonical, int(capacity_text), int(reserve_text)))
    return tuple(overrides)


def plan_admission(settings: GatewaySettings) -> AdmissionPlan:
    """Group routes by resolved upstream and divide every budget by replicas.

    Raises ``ValueError`` for any configuration that would let the replicas
    together exceed a global budget, starve batch completely, or leave
    interactive without reserved headroom.
    """

    replicas = settings.replicas
    if not 1 <= replicas <= MAX_REPLICAS:
        raise ValueError(f"GATEWAY_REPLICAS must be between 1 and {MAX_REPLICAS}")
    if settings.fallback_policy in UNAVAILABLE_FALLBACK_POLICIES:
        raise ValueError(
            f"GATEWAY_FALLBACK_POLICY={settings.fallback_policy} is not implementable: "
            f"{UNAVAILABLE_FALLBACK_POLICIES[settings.fallback_policy]}; only graceful_error is enabled"
        )
    if settings.fallback_policy not in ENABLED_FALLBACK_POLICIES:
        raise ValueError("GATEWAY_FALLBACK_POLICY must be graceful_error")
    if settings.retrieval_readiness_path not in READINESS_PATHS:
        raise ValueError("GATEWAY_RETRIEVAL_READINESS_PATH must be /health or /readyz")
    if settings.medmo_readiness_path not in READINESS_PATHS:
        raise ValueError("GATEWAY_MEDMO_READINESS_PATH must be /health or /readyz")
    if settings.pool_queue_wait_seconds > MAX_POOL_QUEUE_WAIT_SECONDS:
        raise ValueError(f"GATEWAY_POOL_QUEUE_WAIT_SECONDS must be at most {MAX_POOL_QUEUE_WAIT_SECONDS}")
    # The bounded pre-dispatch wait plus a connect must fit well inside the
    # aligned request window, never extend it.
    if settings.pool_queue_wait_seconds + settings.connect_timeout_seconds >= settings.request_timeout_seconds:
        raise ValueError("GATEWAY_POOL_QUEUE_WAIT_SECONDS must fit inside GATEWAY_REQUEST_TIMEOUT_SECONDS")
    if not 1 <= settings.pool_queue_max_waiters <= 1024:
        raise ValueError("GATEWAY_POOL_QUEUE_MAX_WAITERS must be between 1 and 1024")
    if not 1 <= settings.batch_retry_after_seconds <= 300:
        raise ValueError("GATEWAY_BATCH_RETRY_AFTER_SECONDS must be between 1 and 300")
    if not 1 <= settings.breaker_failure_threshold <= 1000:
        raise ValueError("GATEWAY_BREAKER_FAILURE_THRESHOLD must be between 1 and 1000")
    if not 0 < settings.breaker_open_seconds <= 600:
        raise ValueError("GATEWAY_BREAKER_OPEN_SECONDS must be within (0, 600]")
    if not 1 <= settings.breaker_close_successes <= 100:
        raise ValueError("GATEWAY_BREAKER_CLOSE_SUCCESSES must be between 1 and 100")
    if not 1 <= settings.breaker_half_open_max_probes <= 100:
        raise ValueError("GATEWAY_BREAKER_HALF_OPEN_MAX_PROBES must be between 1 and 100")
    if not 0 < settings.readyz_cache_seconds <= 300:
        raise ValueError("GATEWAY_READYZ_CACHE_SECONDS must be within (0, 300]")
    if not 0 < settings.readyz_probe_timeout_seconds <= 30 or (
        settings.readyz_probe_timeout_seconds >= settings.request_timeout_seconds
    ):
        raise ValueError("GATEWAY_READYZ_PROBE_TIMEOUT_SECONDS must be within (0, 30] and below the request timeout")

    groups: dict[tuple[str, str, int, str], list[str]] = {}
    urls: dict[tuple[str, str, int, str], str] = {}
    for route, url in settings.route_upstreams().items():
        identity = upstream_identity(url)
        groups.setdefault(identity, []).append(route)
        urls.setdefault(identity, url)
    overrides = {label: (capacity, reserve) for label, capacity, reserve in settings.pool_overrides}
    pools: list[PoolPlan] = []
    route_pool: list[tuple[str, str]] = []
    for identity, members in groups.items():
        routes = tuple(sorted(members))
        label = pool_label(routes)
        global_capacity, global_reserve = overrides.pop(
            label, (settings.pool_max_inflight, settings.pool_interactive_reserve)
        )
        if global_reserve < 1 or global_reserve >= global_capacity:
            raise ValueError(f"pool {label}: interactive reserve must be at least 1 and below capacity")
        capacity = global_capacity // replicas
        reserve = -(-global_reserve // replicas)
        if capacity - reserve < 1:
            raise ValueError(
                f"pool {label}: per-replica capacity {capacity} minus reserve {reserve} leaves batch no slot; "
                "raise the pool capacity or lower GATEWAY_REPLICAS"
            )
        ceilings: list[tuple[str, int]] = []
        for route in routes:
            per_replica = settings.route_ceiling(route) // replicas
            if per_replica < 1:
                raise ValueError(f"route {route}: its in-flight ceiling must be at least GATEWAY_REPLICAS")
            ceilings.append((route, min(per_replica, capacity)))
        readiness_path = settings.medmo_readiness_path if ROUTE_CHAT in routes else settings.retrieval_readiness_path
        pools.append(PoolPlan(
            label=label, upstream=urls[identity], routes=routes, readiness_path=readiness_path,
            global_capacity=global_capacity, global_interactive_reserve=global_reserve,
            capacity=capacity, interactive_reserve=reserve, route_ceilings=tuple(ceilings),
        ))
        route_pool.extend((route, label) for route in routes)
    if overrides:
        raise ValueError(
            "GATEWAY_POOL_OVERRIDES names a pool that the configured upstream URLs do not form: "
            + ", ".join(sorted(overrides))
        )
    rate = settings.rate_limit_requests_per_minute // replicas
    rate_reserve = -(-settings.rate_limit_interactive_reserve_per_minute // replicas)
    if rate - rate_reserve < 1:
        raise ValueError(
            "GATEWAY_RATE_LIMIT_INTERACTIVE_RESERVE_PER_MINUTE must leave batch at least one request "
            "per minute per replica"
        )
    return AdmissionPlan(
        replicas=replicas,
        pools=tuple(sorted(pools, key=lambda pool: pool.label)),
        route_pool=tuple(sorted(route_pool)),
        rate_limit_per_minute=rate,
        rate_limit_interactive_reserve=rate_reserve,
    )


def _service_key(value: str) -> bool:
    """Keep key comparison safe and keyrings bounded before requests arrive."""
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 512
        and value.isascii()
        and all("!" <= character <= "~" for character in value)
    )


def _proxy_token() -> str:
    path = os.getenv('MODAL_PROXY_TOKEN_FILE')
    if path is not None:
        try:
            target = Path(path)
            if not target.is_file() or target.stat().st_size > 4096:
                raise ValueError
            token = target.read_text().strip()
            if token.startswith('MODAL_PROXY_TOKEN='):
                token = token.removeprefix('MODAL_PROXY_TOKEN=')
            if not token or any(c.isspace() for c in token) or not token.isascii():
                raise ValueError
            return token
        except (OSError, ValueError):
            raise ValueError('MODAL_PROXY_TOKEN_FILE is missing or invalid') from None
    token = os.getenv('MODAL_PROXY_TOKEN', '').strip()
    if not token:
        raise ValueError('MODAL_PROXY_TOKEN or MODAL_PROXY_TOKEN_FILE is required')
    return token
