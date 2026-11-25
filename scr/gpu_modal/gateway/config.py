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

from dataclasses import dataclass, field
import math
import os
from urllib.parse import urlparse


# The model client permits one image of at most 10 MiB.  Four lossless images
# (owner, 2026-11-16: never re-encoded) in base64 plus the small
# OpenAI-compatible JSON envelope stay below this hard 32 MiB transport cap.
MAX_CHAT_IMAGE_BYTES = 10 * 1024 * 1024
# This is the deployed MedMO Qwen3-VL processor maximum from its immutable
# ``preprocessor_config.json``.  Keeping the Gateway at the same decoded-pixel
# ceiling lets the native worker reserve visual context from that processor
# contract instead of guessing from compressed image bytes.
MAX_CHAT_IMAGE_PIXELS = 1_638_400
# Mirrors Qwen's ``smart_resize`` guard. A compressed, narrow image can fit
# the pixel cap yet still be rejected by the processor for its aspect ratio.
MAX_CHAT_IMAGE_ASPECT_RATIO = 200
MAX_CHAT_IMAGE_REQUEST_BYTES = 32 * 1024 * 1024
# Images one question may carry (2026-11-03).  The application prepares each to
# one JPEG within MAX_CHAT_IMAGE_PIXELS first, so four stay far below the
# request cap.  Mirrors ``scr.shared.image_type.MAX_QUESTION_IMAGES`` (this
# separately deployed package imports nothing from the application).
MAX_CHAT_IMAGES = 4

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
#: The gateway's short cold-start retry (see ``GatewaySettings``): long waits
#: belong to the dispatcher's durable answer queue, not to a held connection.
DEFAULT_COLD_START_RETRY_BUDGET_SECONDS = 20.0
#: The hard ceiling is the old 300 s only so the Kubernetes manifest, which is
#: outside this project's Docker scope and is not edited, still validates; a
#: deployment should not come near it (see ``GatewaySettings``).
MAX_COLD_START_RETRY_BUDGET_SECONDS = 300.0
DEFAULT_COLD_START_RETRY_MAX_ATTEMPTS = 8
MAX_COLD_START_RETRY_MAX_ATTEMPTS = 64
#: Capacity plan 2026-11-09: a request that finds its pool full waits about a
#: minute in the bounded queue instead of a 503, so the ceiling is 120 s (was
#: 5 s).  It must still fit inside the request window (``plan_admission``).
MAX_POOL_QUEUE_WAIT_SECONDS = 120.0
#: ``GATEWAY_UPSTREAM_MAX_CONNECTIONS`` bounds (capacity plan 2026-11-09).
#: Unset keeps httpx's own pool limits (100 connections, 20 kept alive).
MIN_UPSTREAM_MAX_CONNECTIONS = 1
MAX_UPSTREAM_MAX_CONNECTIONS = 4096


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


def _non_negative_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be zero or positive")
    return value


def _optional_positive_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be positive")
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
    # The co-resident query service's ``/health`` proves only that its HTTP
    # process is alive; its ``/readyz`` requires SGLang, BGE-M3 and the
    # reranker loaded.  ``/readyz`` is therefore the default.  ``/health``
    # stays accepted for a standalone MedMO deployment that has no ``/readyz``.
    medmo_readiness_path: str = "/readyz"
    hybrid_embedding_url: str = field(default="", repr=False)
    #: Plan 2026-11-10 (phase 3.2): the GPU app's scale control function
    #: (``GPU_SCALE_URL`` from prepare2).  Empty leaves backlog scale-out off.
    gpu_scale_url: str = field(default="", repr=False)
    request_timeout_seconds: float = 660.0
    connect_timeout_seconds: float = 10.0
    body_read_timeout_seconds: float = 30.0
    max_concurrent_body_reads: int = 32
    max_request_bytes: int = 10 * 1024 * 1024
    max_chat_image_request_bytes: int = MAX_CHAT_IMAGE_REQUEST_BYTES
    # Per *process*: bounds this gateway's own sockets and memory.  It is not
    # a GPU budget and is not divided by replicas; the pools below are.
    max_inflight_requests: int = 32
    # Per-route ceilings *inside* the route's pool, declared globally.  They
    # stop long generations from occupying every slot of a shared pool -- the
    # embedding a student's search needs precedes the generation, so chat may
    # never take the whole pool.  A ceiling above its pool's capacity is inert.
    # Chat 6 is the ADR-0001 section 2.4 upper bound (bf16 KV, 8,064 tokens).
    max_inflight_chat: int = 6
    max_inflight_embedding: int = 8
    max_inflight_rerank: int = 8
    rate_limit_requests_per_minute: int = 120
    # The gateway's cold-start retry is short on purpose (2026-11-01)
    # ---------------------------------------------------------------
    # The owner's decision: a student's question waits for a sleeping or busy
    # GPU in the dispatcher's **durable job table**, up to one 8-minute
    # deadline from acceptance (``RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS``,
    # ``scr/integrations/answer_queue_wait.py``) -- never in an HTTP
    # connection held open here.  The only 300 s left in the system is the
    # Modal container's idle ``scaledown_window``; it is not a retry budget.
    #
    # So this budget only smooths a *brief* upstream 503 (a container that is
    # just finishing its load, a replica scaling up), then gives the caller a
    # fast, clear answer: an idempotent call relays the upstream 503
    # (``not_ready``) and a generation's readiness gate refuses with
    # ``503`` + ``X-RAG-Dispatch-State: not-dispatched``.  The dispatcher reads
    # either as "the model is starting" and requeues the answer with its own
    # doubling backoff (5 s up to 30 s).
    #
    # 20 s, because: it is four doublings of ``app.py``'s ``min(2 ** (attempt
    # - 1), 16, remaining)`` backoff (attempts at 0, 1, 3, 7 and 15 s), enough
    # to ride out a short blip; it is well below the
    # application's 90 s retrieval-embedding timeout, so the caller always gets
    # the gateway's answer and never its own timeout; and it holds a worker
    # connection and a pool slot for at most 20 s instead of 300 s, which is
    # what let a cold start starve the pool.  An override above about 60 s
    # would outlast that client timeout; the hard ceiling
    # (``MAX_COLD_START_RETRY_BUDGET_SECONDS``) stays at the old 300 s only so
    # the untouched Kubernetes manifest still validates.  The budget bounds
    # only *whether another attempt starts*; one attempt that reached a
    # serving upstream keeps the full ``request_timeout_seconds``.
    #
    # The attempt ceiling of 8 is headroom, never the binding limit: with zero
    # upstream latency only five attempts fit in 20 s, so the budget is the
    # real bound.  ``app.py``'s two-charge policy commits at most two
    # allocation units per logical operation however many attempts run.
    cold_start_retry_budget_seconds: float = DEFAULT_COLD_START_RETRY_BUDGET_SECONDS
    cold_start_retry_max_attempts: int = DEFAULT_COLD_START_RETRY_MAX_ATTEMPTS
    medmo_readiness_ttl_seconds: float = 15.0
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    service_auth_mode: str = "development"
    environment: str = "development"
    service_auth_site: str | None = None
    # --- upstream pools, priority classes and replicas ---------------------
    replicas: int = 1
    expected_workers: int | None = None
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
    # --- upstream HTTP client (capacity plan 2026-11-09) ----------------------
    #: Connections the one upstream httpx client may open (and keep alive).
    #: ``None`` keeps httpx's default limits (100 / 20 kept alive), the
    #: behaviour before this setting.  Each in-flight Modal request holds one
    #: HTTP/1.1 connection, so a deployment that admits more requests than 100
    #: must raise it to its in-flight ceiling or requests queue inside httpx
    #: (``PoolTimeout`` after the connect timeout).
    upstream_max_connections: int | None = None
    #: Plan 2026-11-11 wave 2.1: one replay-store Redis client per worker for
    #: the app's lifetime instead of a new connection per signed request.
    #: Same SET NX key and TTL, same durability check at start-up, and the
    #: same redis-py retry policy as the per-request client.  ``False`` is the
    #: old behaviour.
    replay_store_shared: bool = False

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
            medmo_readiness_path=os.getenv("GATEWAY_MEDMO_READINESS_PATH", "/readyz").strip(),
            hybrid_embedding_url=os.getenv("HYBRID_BGE_SERVER_URL", "").strip().rstrip("/"),
            gpu_scale_url=os.getenv("GPU_SCALE_URL", "").strip().rstrip("/"),
            request_timeout_seconds=_positive_float("GATEWAY_REQUEST_TIMEOUT_SECONDS", "660"),
            connect_timeout_seconds=_positive_float("GATEWAY_CONNECT_TIMEOUT_SECONDS", "10"),
            body_read_timeout_seconds=_positive_float("GATEWAY_BODY_READ_TIMEOUT_SECONDS", "30"),
            max_concurrent_body_reads=_positive_int("GATEWAY_MAX_CONCURRENT_BODY_READS", "32"),
            max_request_bytes=_positive_int("GATEWAY_MAX_REQUEST_BYTES", str(10 * 1024 * 1024)),
            max_chat_image_request_bytes=_positive_int(
                "GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES", str(MAX_CHAT_IMAGE_REQUEST_BYTES)
            ),
            max_inflight_requests=_positive_int("GATEWAY_MAX_INFLIGHT_REQUESTS", "32"),
            max_inflight_chat=_positive_int("GATEWAY_MAX_INFLIGHT_CHAT", "6"),
            max_inflight_embedding=_positive_int("GATEWAY_MAX_INFLIGHT_EMBEDDING", "8"),
            max_inflight_rerank=_positive_int("GATEWAY_MAX_INFLIGHT_RERANK", "8"),
            rate_limit_requests_per_minute=_positive_int("GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE", "120"),
            cold_start_retry_budget_seconds=_positive_float(
                "GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", str(DEFAULT_COLD_START_RETRY_BUDGET_SECONDS)
            ),
            cold_start_retry_max_attempts=_positive_int(
                "GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS", str(DEFAULT_COLD_START_RETRY_MAX_ATTEMPTS)
            ),
            medmo_readiness_ttl_seconds=_positive_float("GATEWAY_MEDMO_READINESS_TTL_SECONDS", "15"),
            service_auth_mode=os.getenv("GATEWAY_SERVICE_AUTH_MODE", "development").strip().lower(),
            environment=os.getenv("GATEWAY_ENVIRONMENT", "development").strip().lower(),
            service_auth_site=os.getenv("GATEWAY_SERVICE_AUTH_SITE", "").strip() or None,
            replicas=_positive_int("GATEWAY_REPLICAS", "1"),
            expected_workers=_optional_positive_int("GATEWAY_EXPECTED_WORKERS"),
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
            upstream_max_connections=_optional_positive_int("GATEWAY_UPSTREAM_MAX_CONNECTIONS"),
            replay_store_shared=_strict_boolean("GATEWAY_REPLAY_STORE_SHARED", False),
        )
        if not settings.api_keys:
            raise ValueError("GATEWAY_API_KEY or GATEWAY_API_KEYS is required")
        if not settings.max_request_bytes <= settings.max_chat_image_request_bytes <= MAX_CHAT_IMAGE_REQUEST_BYTES:
            raise ValueError("GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES must be within the bounded chat image envelope")
        if not settings.modal_proxy_token:
            raise ValueError("MODAL_PROXY_TOKEN is required")
        if settings.medmo_readiness_path not in READINESS_PATHS:
            raise ValueError("GATEWAY_MEDMO_READINESS_PATH must be /health or /readyz")
        for name, url in (("MEDMO_SERVER_URL", settings.medmo_url), ("BGE_SERVER_URL", settings.embedding_url), ("RERANKER_SERVER_URL", settings.reranker_url)):
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
                raise ValueError(f"{name} must be a base HTTPS URL")
        if settings.hybrid_embedding_url:
            parsed = urlparse(settings.hybrid_embedding_url)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
                raise ValueError("HYBRID_BGE_SERVER_URL must be a base HTTPS URL")
        if settings.gpu_scale_url:
            parsed = urlparse(settings.gpu_scale_url)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
                raise ValueError("GPU_SCALE_URL must be a base HTTPS URL")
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
        return settings

    def request_body_limit(self, *, method: str, path: str) -> int:
        """Return the only route-specific larger signed envelope."""

        if method == "POST" and path == "/v1/chat/completions":
            return self.max_chat_image_request_bytes
        return self.max_request_bytes

    def route_upstreams(self) -> dict[str, str]:
        """Return ``route -> upstream base URL`` for every enabled route."""

        routes = {
            ROUTE_CHAT: self.medmo_url,
            ROUTE_EMBEDDING: self.embedding_url,
            ROUTE_RERANK: self.reranker_url,
        }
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
    if not 0 < settings.cold_start_retry_budget_seconds <= MAX_COLD_START_RETRY_BUDGET_SECONDS:
        raise ValueError(
            f"GATEWAY_COLD_START_RETRY_BUDGET_SECONDS must be within (0, {MAX_COLD_START_RETRY_BUDGET_SECONDS:g}]: "
            "a long wait for a cold model belongs to the dispatcher's durable queue"
        )
    if settings.cold_start_retry_budget_seconds >= settings.request_timeout_seconds:
        raise ValueError("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS must be below GATEWAY_REQUEST_TIMEOUT_SECONDS")
    if not 1 <= settings.cold_start_retry_max_attempts <= MAX_COLD_START_RETRY_MAX_ATTEMPTS:
        raise ValueError(f"GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS must be between 1 and {MAX_COLD_START_RETRY_MAX_ATTEMPTS}")
    if settings.upstream_max_connections is not None and not (
        MIN_UPSTREAM_MAX_CONNECTIONS <= settings.upstream_max_connections <= MAX_UPSTREAM_MAX_CONNECTIONS
    ):
        raise ValueError(
            f"GATEWAY_UPSTREAM_MAX_CONNECTIONS must be between {MIN_UPSTREAM_MAX_CONNECTIONS} "
            f"and {MAX_UPSTREAM_MAX_CONNECTIONS}"
        )
    if not 0 < settings.body_read_timeout_seconds <= 300:
        raise ValueError("GATEWAY_BODY_READ_TIMEOUT_SECONDS must be within (0, 300]")
    if not 1 <= settings.max_concurrent_body_reads <= 1024:
        raise ValueError("GATEWAY_MAX_CONCURRENT_BODY_READS must be between 1 and 1024")
    if settings.expected_workers is not None and not 1 <= settings.expected_workers <= MAX_REPLICAS:
        raise ValueError("GATEWAY_EXPECTED_WORKERS is out of range")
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
