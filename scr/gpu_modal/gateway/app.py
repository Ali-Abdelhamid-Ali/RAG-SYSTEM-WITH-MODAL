"""Hardened OpenAI-compatible gateway in front of the Modal model services.

Admission is per **upstream pool** (routes sharing one resolved upstream share
one budget), with ``interactive`` > ``batch`` priority classes, a circuit
breaker per pool, a fallback-policy seam whose only enabled option is
``graceful_error``, readiness that verifies the upstream model rather than the
port, and per-tenant rate limits and token metering.  See ``config.py`` for the
pool and replica arithmetic and ``admission.py`` for the admission, queueing and
breaker rules.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
from io import BytesIO
import json
import logging
import secrets
import struct
import sys
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders

from scr.observability import (
    configure_observability_identity,
    configure_safe_namespace_logging,
    current_correlation_context,
    log_metric,
    outbound_trace_headers,
    scrape_registry,
    start_observability_span,
    trusted_trace_fields,
    suppress_unsafe_transport_loggers,
    validate_traceparent,
)

from . import telemetry
from .admission import (
    OPEN,
    AdmissionRefused,
    BreakerPermit,
    CircuitBreaker,
    FixedWindowRateLimiter,
    PoolAdmission,
    PoolSlot,
    parse_priority,
    pool_route_label,
)
from .config import (
    FALLBACK_GRACEFUL_ERROR,
    GatewaySettings,
    MAX_CHAT_IMAGE_ASPECT_RATIO,
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_IMAGES,
    MAX_CHAT_IMAGE_PIXELS,
    PRIORITY_HEADER,
    PRIORITY_INTERACTIVE,
    ROUTE_CHAT,
    ROUTE_EMBEDDING,
    ROUTE_HYBRID,
    ROUTE_RERANK,
    PoolPlan,
    plan_admission,
)

LOGGER = logging.getLogger("modal_gateway")
MEDMO_MODEL = "medmo-8b-fp8"
EMBEDDING_MODEL = "bge-m3"
RERANKER_MODEL = "bge-reranker-v2-m3"
HYBRID_EMBEDDING_MODEL = "bge-m3-hybrid-v1"

REQUESTS = Counter("gateway_requests_total", "Gateway requests", ("route", "status"))
UPSTREAM_REQUESTS = Counter("gateway_upstream_requests_total", "Modal upstream requests", ("service", "status"))
COLD_START_RETRIES = Counter("gateway_cold_start_retries_total", "Retries after Modal 503", ("service",))
INFLIGHT = Gauge("gateway_inflight_requests", "Requests currently admitted", ("service",))
LATENCY = Histogram("gateway_request_duration_seconds", "Gateway request duration", ("route",))
DISPATCH_STATE_HEADER = "X-RAG-Dispatch-State"
FALLBACK_HEADER = "X-RAG-Fallback"

#: Model service name -> closed route vocabulary used by pools and metrics.
SERVICE_ROUTE = {
    MEDMO_MODEL: ROUTE_CHAT,
    EMBEDDING_MODEL: ROUTE_EMBEDDING,
    RERANKER_MODEL: ROUTE_RERANK,
    HYBRID_EMBEDDING_MODEL: ROUTE_HYBRID,
}
PATH_ROUTE = {
    "/v1/chat/completions": ROUTE_CHAT,
    "/v1/embeddings": ROUTE_EMBEDDING,
    "/v1/rerank": ROUTE_RERANK,
    "/v1/hybrid/embeddings": ROUTE_HYBRID,
}
#: Path -> ``route_label`` of the request's log line; any other path is
#: ``unmatched``, so a caller-chosen path never becomes a label.
LOG_ROUTE_LABELS = {
    **PATH_ROUTE,
    "/healthz": "healthz",
    "/readyz": "readyz",
    "/health": "health",
    "/metrics": "metrics",
    "/v1/models": "models",
    "/v1/gpu/scale": "gpu_scale",
}


def _note_refusal(request: Request, reason: str) -> None:
    """Name why this request is refused (a fixed code) for its ``http_request`` line.

    The first reason wins: it is the gate that refused, not a later wrapper.
    """

    if getattr(request.state, "refusal_reason", None) is None:
        request.state.refusal_reason = reason


def _validate_worker_count(expected: int | None, replicas: int, argv: list[str]) -> None:
    """Verify the process supervisor's explicit worker count at startup."""
    if expected is None:
        return
    values = []
    for index, argument in enumerate(argv):
        if argument == "--workers":
            values.append(argv[index + 1] if index + 1 < len(argv) else "")
        elif argument.startswith("--workers="):
            values.append(argument.partition("=")[2])
    if len(values) != 1 or values[0] != str(expected) or replicas != expected:
        raise ValueError("gateway worker count does not match the admission divisor")


def _error(code: int, message: str, error_type: str = "api_error", *, headers: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(status_code=code, detail={"error": {"message": message, "type": error_type}}, headers=headers)


def _admission_error(code: int, message: str, *, retry_after: str) -> HTTPException:
    """Mark only gateway-owned refusal before any Modal dispatch occurs.

    Upstream headers are never relayed, so this marker is a narrow proof a
    worker may safely requeue.  Every unmarked timeout/5xx remains ambiguous.
    """

    return _error(
        code,
        message,
        "rate_limit_error",
        headers={"Retry-After": retry_after, DISPATCH_STATE_HEADER: "not-dispatched"},
    )


def _graceful_error(error: HTTPException) -> HTTPException:
    """The one implemented fallback: the same explicit, fast, structured error.

    It changes no status code and no body, and keeps every existing header --
    in particular ``X-RAG-Dispatch-State: not-dispatched`` where the gateway
    proved it never dispatched -- and adds only ``X-RAG-Fallback`` so a caller
    and an operator can see which policy produced the response.
    """

    headers = dict(error.headers or {})
    headers[FALLBACK_HEADER] = FALLBACK_GRACEFUL_ERROR
    return HTTPException(status_code=error.status_code, detail=error.detail, headers=headers)


#: The fallback seam.  ``smaller_model``, ``external_api`` and
#: ``cached_answer`` are deliberately absent: there is no second model, no
#: approved external API and no answer cache, and ``plan_admission`` refuses a
#: configuration that names them rather than letting it look real.
FALLBACK_HANDLERS = {FALLBACK_GRACEFUL_ERROR: _graceful_error}


def _fallback(request: Request, pool_label: str, reason: str, error: HTTPException) -> HTTPException:
    policy = request.app.state.settings.fallback_policy
    telemetry.FALLBACKS.labels(pool_label, policy, reason).inc()
    _note_refusal(request, reason)
    return FALLBACK_HANDLERS[policy](error)


def _failure_reason(status_code: int) -> str:
    return {503: "not_ready", 504: "retry_deadline"}.get(status_code, "upstream_unreachable")


def _upstream_failure(request: Request, permit: BreakerPermit, pool_label: str, error: HTTPException) -> HTTPException:
    """Classify a gateway-raised error after admission and return what to raise.

    A 4xx is not an upstream failure.  Every other
    5xx the gateway raises here -- unreachable upstream, retry deadline,
    generation readiness refused -- is one breaker failure and goes through
    the fallback policy.
    """

    if error.status_code < 500:
        return error
    permit.failure()
    return _fallback(request, pool_label, _failure_reason(error.status_code), error)


def _upstream_headers(settings: GatewaySettings, request_id: str) -> dict[str, str]:
    # P11: forward the active W3C ``traceparent`` (the authenticated
    # ``gateway_request`` span) so the model-service hop nests under one
    # parent.  ``outbound_trace_headers`` emits only a validated v00 value, or
    # nothing when no span is active (e.g. an unauthenticated readiness probe).
    return {
        "Authorization": f"Bearer {settings.modal_proxy_token}",
        "X-Request-ID": request_id,
        **outbound_trace_headers(),
    }


def _upstream_failed(upstream: httpx.Response) -> bool:
    """Whether an upstream answer counts against the circuit breaker.

    A 503 the GPU server marks ``X-RAG-Refusal: admission_full`` is
    backpressure from a healthy, saturated server (its ``max_inputs`` are in
    use), not an outage; counting it opened the circuit for 30 s after five of
    them under load (plan 2026-11-10).  Every other 5xx still counts.
    """

    if upstream.status_code == 503 and upstream.headers.get("X-RAG-Refusal") == "admission_full":
        return False
    return upstream.status_code >= 500


#: GPU-server refusals answered before SGLang saw the request: its admission
#: limit, or a connection to SGLang that could not be made.
NOT_DISPATCHED_REFUSALS = frozenset({"admission_full", "sglang_not_reached"})


def _relayed_refusal_headers(upstream: httpx.Response) -> dict[str, str]:
    """Headers a relayed GPU-server refusal keeps for the caller.

    ``admission_full`` is returned before the request reaches SGLang, so it is
    provably not dispatched.  Without the marker the client counted it as an
    unknown upstream 5xx and left the answer ``uncertain`` (2026-11-29 burst);
    with it the dispatcher requeues the answer inside its deadline.
    """

    if upstream.status_code == 503 and upstream.headers.get("X-RAG-Refusal") in NOT_DISPATCHED_REFUSALS:
        return {"Retry-After": upstream.headers.get("Retry-After") or "1", DISPATCH_STATE_HEADER: "not-dispatched"}
    return {}


def _web_function_headers(settings: GatewaySettings, request_id: str) -> dict[str, str]:
    """Proxy auth for a Modal web *function* (``Modal-Key``/``Modal-Secret``).

    Modal documents the single ``Authorization: Bearer <id>.<secret>`` form for
    Servers; for a ``requires_proxy_auth`` web function it documents the two
    headers (Modal proxy-token guide).  The token is ``<id>.<secret>``.
    """

    key, _, secret = settings.modal_proxy_token.partition(".")
    return {"Modal-Key": key, "Modal-Secret": secret, "X-Request-ID": request_id, **outbound_trace_headers()}


def _model_error(expected: str) -> HTTPException:
    return _error(400, f"This endpoint only supports model '{expected}'", "invalid_request_error")


def _cold_start_monotonic() -> float:
    return time.monotonic()


def _safe_request_id(supplied_id: str) -> str:
    """Keep request correlation useful without admitting arbitrary log content."""

    if 1 <= len(supplied_id) <= 128 and supplied_id.isascii() and all(character.isalnum() or character in "-_." for character in supplied_id):
        return supplied_id
    return str(uuid.uuid4())


def _gateway_stage(event: str, *, stage: str, request_id: str, outcome: str | None = None, **fields: Any) -> None:
    """Emit bounded Gateway telemetry without request bodies, URLs, or errors."""

    correlation = current_correlation_context()
    payload: dict[str, Any] = {
        "stage": stage,
        "trace_id": correlation.get("trace_id", request_id),
        "request_id": request_id,
        "provider": "gateway",
        **fields,
    }
    if outcome is not None:
        payload["outcome"] = outcome
    log_metric(event, **payload)


def _authenticated_api_key_id(authorization_values: list[str], keys: tuple[str, ...]) -> str | None:
    """Return a stable, non-secret key identifier for one unambiguous header.

    ``compare_digest`` on ``str`` rejects non-ASCII operands.  Validate shape
    before comparison so a malformed client header becomes the documented 401
    response instead of a server error.  Multiple Authorization headers are
    intentionally rejected rather than relying on proxy-specific selection.
    """
    if len(authorization_values) != 1:
        return None
    authorization = authorization_values[0]
    if not isinstance(authorization, str) or not authorization.isascii() or len(authorization) > 1024:
        return None
    scheme, separator, supplied = authorization.partition(" ")
    if scheme.lower() != "bearer" or separator != " " or not supplied or supplied != supplied.strip():
        return None
    if any(not key.isascii() for key in keys):
        return None
    if not any(secrets.compare_digest(supplied, key) for key in keys):
        return None
    return hashlib.sha256(supplied.encode("ascii")).hexdigest()[:12]


async def _json_body(request: Request) -> dict[str, Any]:
    limit = request.app.state.settings.request_body_limit(method=request.method, path=request.url.path)
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _error(413, "Request body is too large", "invalid_request_error")
        chunks.append(chunk)
    body = b"".join(chunks)
    request.state.gateway_raw_body_bytes = len(body)
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        raise _error(400, "Request body must be JSON", "invalid_request_error") from None
    if not isinstance(parsed, dict):
        raise _error(400, "Request body must be an object", "invalid_request_error")
    return parsed


#: Fields the GPU server alone may set (mirrors its ``SERVER_ONLY_CHAT_FIELDS``,
#: pinned by a test): refused here too, as a second line (2026-11-08).
SERVER_ONLY_CHAT_FIELDS = frozenset({"custom_logit_processor", "custom_params"})


def _validate_chat_image_payload(request: Request, body: dict[str, Any]) -> None:
    """Permit exactly one verified inline image in an otherwise normal chat body.

    The route's larger signed envelope covers base64 image bytes only.  Text,
    metadata, whitespace, and JSON structure retain the generic request cap,
    which prevents a tiny valid image from carrying an oversized prompt.
    """

    image_count = 0
    encoded_image_bytes = 0
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) > 64:
        raise _error(400, "messages must be a bounded array", "invalid_request_error")
    for message in messages:
        if not isinstance(message, dict):
            raise _error(400, "message must be an object", "invalid_request_error")
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in {"text", "image_url"}:
                raise _error(400, "message content type is unsupported", "invalid_request_error")
            if part["type"] == "text":
                if not isinstance(part.get("text"), str):
                    raise _error(400, "message text must be a string", "invalid_request_error")
                continue
            image_count += 1
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else None
            if not isinstance(url, str) or not url.startswith("data:image/"):
                raise _error(400, "image_url must be a data URI", "invalid_request_error")
            header, separator, encoded = url.partition(",")
            declared_format = {
                "data:image/png;base64": "PNG",
                "data:image/jpeg;base64": "JPEG",
                "data:image/webp;base64": "WEBP",
            }.get(header)
            if not separator or declared_format is None:
                raise _error(400, "image_url type is unsupported", "invalid_request_error")
            if len(encoded) > 4 * ((MAX_CHAT_IMAGE_BYTES + 2) // 3):
                raise _error(413, "Image payload is too large", "invalid_request_error")
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise _error(400, "image_url must contain valid base64", "invalid_request_error") from None
            if not decoded or len(decoded) > MAX_CHAT_IMAGE_BYTES:
                raise _error(413, "Image payload is too large", "invalid_request_error")
            _validate_decoded_chat_image(decoded, declared_format)
            encoded_image_bytes += len(encoded)
    if image_count > MAX_CHAT_IMAGES:
        raise _error(400, f"At most {MAX_CHAT_IMAGES} images are supported", "invalid_request_error")
    raw_bytes = request.state.gateway_raw_body_bytes
    generic_limit = request.app.state.settings.max_request_bytes
    if raw_bytes > generic_limit:
        # Base64 contains ASCII only and is not escaped in JSON, so removing its
        # exact character count leaves every non-image byte in the raw envelope.
        non_image_bytes = raw_bytes - encoded_image_bytes
        if image_count < 1 or non_image_bytes > generic_limit:
            raise _error(413, "Request body is too large", "invalid_request_error")


def _validate_decoded_chat_image(decoded: bytes, declared_format: str) -> None:
    """Validate the one-image MedMO/Qwen processor contract before proxying."""

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            # Only the declared format's plugin may parse the bytes: without
            # ``formats`` pillow offers them to every registered plugin first.
            with Image.open(BytesIO(decoded), formats=(declared_format,)) as image:
                if image.format != declared_format:
                    raise ValueError("declared image type does not match decoded image")
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > MAX_CHAT_IMAGE_PIXELS:
                    raise ValueError("decoded image dimensions exceed the bounded policy")
                if max(width, height) / min(width, height) > MAX_CHAT_IMAGE_ASPECT_RATIO:
                    raise ValueError("decoded image aspect ratio exceeds the processor policy")
                if bool(getattr(image, "is_animated", False)) or getattr(image, "n_frames", 1) != 1:
                    raise ValueError("animated image formats are unsupported")
                image.verify()
    # pillow reports a corrupt chunk (bad CRC, a truncated IEND) as SyntaxError
    # and a short chunk header as struct.error.  Both are the caller's bad
    # image: a 400, never an unhandled 500 that reads as an uncertain upstream.
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        struct.error,
        UnidentifiedImageError,
        ValueError,
    ):
        raise _error(
            400,
            "image_url must contain one valid static image within the 1638400-pixel processor limit",
            "invalid_request_error",
        ) from None


def _metric_route(scope: dict[str, Any]) -> str:
    """Use a bounded route label; never turn attacker-controlled paths into series."""

    path = getattr(scope.get("route"), "path", None)
    return path if isinstance(path, str) else "unmatched"


class _GatewayRequestContextMiddleware:
    """Pure ASGI request accounting that keeps a verified span through streaming.

    Function middleware uses a task boundary around ``StreamingResponse``.  This
    wrapper instead awaits the complete ASGI response in the same task that owns
    the span's ContextVar tokens, so an authenticated stream can be ended safely
    on its final byte, client disconnect, or exception.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        headers = Headers(scope=scope)
        state["request_id"] = _safe_request_id(headers.get("x-request-id", ""))
        started = time.perf_counter()
        status_code = 500
        failure: BaseException | None = None

        async def send_with_context(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                response_headers = MutableHeaders(scope=message)
                response_headers["X-Request-ID"] = state["request_id"]
                response_headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            content_lengths = headers.getlist("content-length")
            if len(content_lengths) == 1 and content_lengths[0].isdigit():
                configured = scope["app"].state.settings.request_body_limit(
                    method=str(scope.get("method", "")), path=str(scope.get("path", ""))
                )
                if int(content_lengths[0]) > configured:
                    response = Response(
                        status_code=413,
                        content=json.dumps({"error": {"message": "Request body is too large", "type": "invalid_request_error"}}),
                        media_type="application/json",
                    )
                    await response(scope, receive, send_with_context)
                    return
            await self.app(scope, receive, send_with_context)
        except BaseException as error:
            failure = error
            raise
        finally:
            route = _metric_route(scope)
            duration_ms = int((time.perf_counter() - started) * 1000)
            LATENCY.labels(route).observe(duration_ms / 1000)
            REQUESTS.labels(route, str(status_code)).inc()
            refusal_reason = state.get("refusal_reason")
            if refusal_reason is None and status_code >= 400:
                refusal_reason = f"http_{status_code}"
            _gateway_stage(
                "stage_end" if status_code < 400 else "stage_failure",
                stage="http_request", request_id=state["request_id"],
                outcome="success" if status_code < 400 else "failure",
                duration_ms=duration_ms, http_status=status_code,
                route_label=LOG_ROUTE_LABELS.get(str(scope.get("path", "")), "unmatched"),
                **({"refusal_reason": refusal_reason} if refusal_reason is not None else {}),
            )
            span = state.pop("gateway_observability_span", None)
            if span is not None:
                if failure is None and status_code >= 400:
                    span.end(_GatewayHttpFailure())
                else:
                    span.end(failure)


class _GatewayHttpFailure(RuntimeError):
    """Safe synthetic span status for a handled, non-success HTTP response."""


def _priority(request: Request) -> str:
    return getattr(request.state, "priority", PRIORITY_INTERACTIVE)


def _pool_for(request: Request, service: str) -> PoolAdmission:
    return request.app.state.route_pools[SERVICE_ROUTE[service]]


async def _acquire(request: Request, service: str) -> PoolSlot:
    """Admit into the route's upstream pool under the request's priority class."""

    pool = _pool_for(request, service)
    priority = _priority(request)
    try:
        slot = await pool.acquire(SERVICE_ROUTE[service], priority)
    except AdmissionRefused as refused:
        telemetry.ADMISSION_REFUSALS.labels(pool.label, priority, refused.reason).inc()
        _note_refusal(request, refused.reason)
        raise _admission_error(
            429, f"{service} is at capacity; retry shortly", retry_after=str(refused.retry_after)
        ) from None
    INFLIGHT.labels(service).inc()
    return slot


def _release(slot: PoolSlot | asyncio.Semaphore, service: str) -> None:
    slot.release()
    INFLIGHT.labels(service).dec()


def _breaker_admit(request: Request, service: str) -> BreakerPermit:
    """Fast, explicit refusal while the pool's circuit is open -- never a timeout."""

    pool = _pool_for(request, service)
    breaker: CircuitBreaker = request.app.state.breakers[pool.label]
    try:
        return breaker.admit()
    except AdmissionRefused as refused:
        telemetry.ADMISSION_REFUSALS.labels(pool.label, _priority(request), refused.reason).inc()
        raise _fallback(
            request,
            pool.label,
            "circuit_open",
            _error(
                503,
                "Upstream model pool is temporarily unavailable; retry later",
                "service_unavailable",
                headers={"Retry-After": str(refused.retry_after), DISPATCH_STATE_HEADER: "not-dispatched"},
            ),
        ) from None


def _global_capacity_refused(request: Request, service: str) -> None:
    telemetry.ADMISSION_REFUSALS.labels(_pool_for(request, service).label, _priority(request), "gateway_capacity").inc()
    _note_refusal(request, "gateway_capacity")


async def _post_with_cold_start_retry(
    request: Request,
    service: str,
    url: str,
    body: dict[str, Any],
    *,
    stream: bool = False,
    retry_upstream_503: bool = True,
) -> httpx.Response:
    """Retry only idempotent/non-generation upstream work after an explicit 503."""
    settings: GatewaySettings = request.app.state.settings
    deadline = _cold_start_monotonic() + settings.cold_start_retry_budget_seconds
    attempt = 0
    while True:
        remaining = deadline - _cold_start_monotonic()
        if remaining <= 0:
            raise _error(504, "Modal model service did not become ready before the retry deadline", "api_error")
        attempt += 1
        upstream_started = time.perf_counter()
        try:
            # The cold-start budget bounds only whether another attempt starts
            # (it is short: a long wait belongs to the dispatcher's durable
            # queue, ``config.py``).  One attempt keeps the full request
            # timeout, so a serving upstream's long embedding batch, rerank
            # or generation stream is never cut by the retry window.
            request_timeout = settings.request_timeout_seconds
            built = request.app.state.http.build_request(
                "POST",
                url,
                json=body,
                headers=_upstream_headers(settings, request.state.request_id),
                # A per-request timeout replaces the client's defaults. Keep the
                # short connection limit.
                timeout=httpx.Timeout(request_timeout, connect=min(settings.connect_timeout_seconds, request_timeout)),
            )
            upstream = await request.app.state.http.send(built, stream=stream)
        except httpx.HTTPError as error:
            _gateway_stage(
                "stage_failure", stage="upstream_headers" if stream else "upstream_response",
                request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - upstream_started) * 1000),
                retry_count=attempt - 1, error_class=type(error).__name__,
            )
            # The exception text is never logged (httpx can include an upstream
            # URL in it): the stage line above carries class, attempt and time.
            UPSTREAM_REQUESTS.labels(service, "network_error").inc()
            raise _error(502, "Modal model service is unreachable") from None
        # Count every received response, including 503s followed by a retry.
        # Client-side timeouts can otherwise leave real upstream attempts invisible.
        UPSTREAM_REQUESTS.labels(service, str(upstream.status_code)).inc()
        if upstream.status_code != 503 or not retry_upstream_503:
            # A streamed send returns at response headers; a normal send has
            # consumed the full upstream body. Keep those timings distinct.
            _gateway_stage(
                "stage_end", stage="upstream_headers" if stream else "upstream_response",
                request_id=request.state.request_id,
                outcome="success" if upstream.status_code < 400 else "failure",
                duration_ms=int((time.perf_counter() - upstream_started) * 1000),
                retry_count=attempt - 1, http_status=upstream.status_code,
                bytes_received=0 if stream else len(upstream.content),
                route_label=SERVICE_ROUTE.get(service, "unmatched"),
            )
            return upstream
        remaining = deadline - _cold_start_monotonic()
        if attempt >= settings.cold_start_retry_max_attempts or remaining <= 0:
            return upstream
        await upstream.aclose()
        COLD_START_RETRIES.labels(service).inc()
        _gateway_stage(
            "medmo_gateway", stage="retry", request_id=request.state.request_id,
            route_label=SERVICE_ROUTE.get(service, "unmatched"), refusal_reason="upstream_503",
            http_status=503, retry_count=attempt,
            duration_ms=int((time.perf_counter() - upstream_started) * 1000),
        )
        await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))


class _MedMoReadinessGate:
    """Per-pod singleflight GET warm-up before an irreversible generation POST.

    A positive result is cached briefly. Failed probes are never cached, and
    every failure is marked as gateway-owned ``not-dispatched`` because the
    Gateway has not sent a completion request yet.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._ready_until = 0.0

    @staticmethod
    def _is_retryable_preflight_error(error: httpx.HTTPError) -> bool:
        """Only retry transport failures for the idempotent readiness GET.

        A completion POST is never retried because a transport failure after
        dispatch cannot prove the model did not begin work.  The health probe
        has no generation side effect, so short-lived connect/read/protocol
        failures may safely use the existing bounded cold-start window.
        """

        return isinstance(error, (httpx.NetworkError, httpx.TimeoutException))

    async def ensure_ready(self, request: Request) -> None:
        """Wait for generation readiness before an irreversible generation POST.

        A GET against a scaled-to-zero Modal container wakes it; a 503 or a
        transport failure is retried within the short cold-start window, and
        past it the request is refused ``503`` + ``not-dispatched`` so the
        dispatcher requeues the answer in its durable queue (``config.py``).
        """
        settings: GatewaySettings = request.app.state.settings
        readiness_started = time.perf_counter()
        deadline = _cold_start_monotonic() + settings.cold_start_retry_budget_seconds
        attempt = 0
        health_http_total_ms = 0
        last_health_status: int | None = None
        last_health_error_class: str | None = None

        def log_not_dispatched(*, lock_wait_ms: int) -> None:
            """Record bounded health evidence without upstream details."""
            _gateway_stage(
                "stage_failure", stage="readiness", request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - readiness_started) * 1000),
                retry_count=max(0, attempt - 1), http_status=last_health_status,
                error_class=last_health_error_class, cache_hit=False,
                lock_wait_ms=lock_wait_ms, health_http_total_ms=health_http_total_ms,
                refusal_reason="not_dispatched", attempts=attempt,
            )

        if _cold_start_monotonic() < self._ready_until:
            _gateway_stage(
                "stage_end", stage="readiness", request_id=request.state.request_id,
                outcome="success", duration_ms=0, retry_count=0, cache_hit=True,
                lock_wait_ms=0, health_http_total_ms=0,
            )
            return
        lock_wait_started = time.perf_counter()
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=max(0.0, deadline - _cold_start_monotonic()))
        except TimeoutError:
            log_not_dispatched(lock_wait_ms=int((time.perf_counter() - lock_wait_started) * 1000))
            raise _admission_error(503, "Modal model service is still warming", retry_after="2") from None
        try:
            lock_wait_ms = int((time.perf_counter() - lock_wait_started) * 1000)
            if _cold_start_monotonic() < self._ready_until:
                _gateway_stage(
                    "stage_end", stage="readiness", request_id=request.state.request_id,
                    outcome="success", duration_ms=int((time.perf_counter() - readiness_started) * 1000),
                    retry_count=0, cache_hit=True, lock_wait_ms=lock_wait_ms,
                    health_http_total_ms=0,
                )
                return
            while True:
                remaining = deadline - _cold_start_monotonic()
                if remaining <= 0:
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is still warming", retry_after="2")
                attempt += 1
                started = time.perf_counter()
                try:
                    timeout = min(settings.request_timeout_seconds, remaining)
                    probe = request.app.state.http.build_request(
                        "GET",
                        settings.medmo_url + settings.medmo_readiness_path,
                        headers=_upstream_headers(settings, request.state.request_id),
                        timeout=httpx.Timeout(timeout, connect=min(settings.connect_timeout_seconds, timeout)),
                    )
                    response = await request.app.state.http.send(probe)
                except httpx.HTTPError as error:
                    http_duration_ms = int((time.perf_counter() - started) * 1000)
                    health_http_total_ms += http_duration_ms
                    last_health_error_class = type(error).__name__
                    _gateway_stage(
                        "medmo_gateway", stage="readiness", request_id=request.state.request_id,
                        refusal_reason="health_network_error", retry_count=attempt - 1,
                        error_class=last_health_error_class, duration_ms=http_duration_ms,
                    )
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_network_error").inc()
                    remaining = deadline - _cold_start_monotonic()
                    if (
                        self._is_retryable_preflight_error(error)
                        and attempt < settings.cold_start_retry_max_attempts
                        and remaining > 0
                    ):
                        COLD_START_RETRIES.labels(MEDMO_MODEL).inc()
                        await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))
                        continue
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is unavailable before dispatch", retry_after="2") from None
                status_code = response.status_code
                last_health_status = status_code
                duration_ms = int((time.perf_counter() - started) * 1000)
                health_http_total_ms += duration_ms
                await response.aclose()
                if 200 <= status_code < 300:
                    self._ready_until = _cold_start_monotonic() + settings.medmo_readiness_ttl_seconds
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_" + str(status_code)).inc()
                    _gateway_stage(
                        "stage_end", stage="readiness", request_id=request.state.request_id,
                        outcome="success", duration_ms=int((time.perf_counter() - readiness_started) * 1000),
                        retry_count=attempt - 1, http_status=status_code, cache_hit=False,
                        lock_wait_ms=lock_wait_ms, health_http_total_ms=health_http_total_ms,
                        attempts=attempt, latency_ms=duration_ms,
                    )
                    return
                remaining = deadline - _cold_start_monotonic()
                if status_code != 503 or attempt >= settings.cold_start_retry_max_attempts or remaining <= 0:
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_" + str(status_code)).inc()
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is still warming", retry_after="2")
                COLD_START_RETRIES.labels(MEDMO_MODEL).inc()
                await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))
        finally:
            self._lock.release()


async def _timed_upstream_stream(
    *,
    upstream: httpx.Response,
    semaphore: PoolSlot | asyncio.Semaphore,
    service: str,
    request_id: str,
    stream_started: float,
    meter: telemetry.StreamMeter | None = None,
) -> AsyncIterator[bytes]:
    """Relay bytes exactly while recording transport timing.

    The first-byte value means the first non-empty raw SSE transport byte. It
    is not a model-token timestamp; ``meter`` (when given) observes TTFT and
    inter-token gaps from content-bearing SSE events, and the final ``usage``
    counts, without retaining any text.  Metering can never alter or break the
    relay: a meter failure disables metering for the stream and nothing else.
    ``transport_result=closed`` only means the upstream stream closed cleanly;
    application code owns answer validity.
    """

    first_raw_byte_ms: int | None = None
    byte_count = 0
    chunk_count = 0
    transport_result = "closed"
    error_class: str | None = None
    try:
        async for chunk in upstream.aiter_raw():
            if meter is not None:
                try:
                    meter.feed(chunk)
                except Exception:
                    meter = None
            if chunk:
                byte_count += len(chunk)
                chunk_count += 1
                if first_raw_byte_ms is None:
                    first_raw_byte_ms = int((time.perf_counter() - stream_started) * 1000)
                    _gateway_stage(
                        "stage_end", stage="first_transport_byte", request_id=request_id,
                        outcome="success", duration_ms=first_raw_byte_ms, bytes_received=len(chunk), chunk_count=1,
                    )
            yield chunk
    except asyncio.CancelledError:
        transport_result = "consumer_closed"
        raise
    except GeneratorExit:
        transport_result = "consumer_closed"
        raise
    except Exception as error:
        transport_result = "stream_error"
        error_class = type(error).__name__
        raise
    finally:
        try:
            await upstream.aclose()
        except Exception as close_error:
            if transport_result == "closed":
                transport_result = "close_error"
                error_class = type(close_error).__name__
            raise
        finally:
            _release(semaphore, service)
            if meter is not None:
                try:
                    meter.finish(transport_result)
                except Exception:
                    pass
            stream_elapsed_ms = int((time.perf_counter() - stream_started) * 1000)
            _gateway_stage(
                "stage_end" if transport_result in {"closed", "consumer_closed"} else "stage_failure",
                stage="stream_closed", request_id=request_id,
                outcome="success" if transport_result == "closed" else ("cancelled" if transport_result in {"client_cancelled", "consumer_closed"} else "failure"),
                duration_ms=stream_elapsed_ms,
                bytes_received=byte_count, chunk_count=chunk_count,
                transport_result=transport_result if transport_result in {"closed", "consumer_closed", "stream_error", "close_error"} else "unknown",
                error_class=error_class,
                route_label=SERVICE_ROUTE.get(service, "unmatched"),
                **({"latency_ms": first_raw_byte_ms} if first_raw_byte_ms is not None else {}),
            )


#: ``GET /readyz?probe=upstream``: the one explicit request that may wake a
#: scale-to-zero upstream when ``GATEWAY_READYZ_PROBE_UPSTREAMS`` is false.
READYZ_PROBE_PARAMETER = "probe"
READYZ_PROBE_UPSTREAM = "upstream"


class _UpstreamReadiness:
    """``/readyz`` verdict per upstream pool: circuit state plus a cached model probe.

    The probe GETs the pool's readiness path -- ``/readyz`` for a pool holding
    chat (the co-resident service requires SGLang, BGE-M3 and the reranker
    loaded), ``/health`` for a standalone BGE/reranker service -- at most once
    per ``readyz_cache_seconds`` per pool (singleflight), with a short timeout.
    An open circuit is not-ready without probing.

    Cost: a probe that reaches a **scale-to-zero** Modal upstream can wake it,
    and a frequent poller would then keep it warm.  A plain ``GET /readyz``
    therefore probes only when ``GATEWAY_READYZ_PROBE_UPSTREAMS=true`` (default
    false); otherwise it reports ``unverified`` pools from breaker state alone
    and contacts nothing.  Waking is a separate, explicit request,
    ``GET /readyz?probe=upstream`` (wake-on-open and the dispatcher's cold-start
    wait, ``scr/integrations/model_gateway_readiness.py``).  Either way the
    upstream is contacted at most once per ``readyz_cache_seconds`` per pool
    (singleflight), however often the route is called -- that cache is the
    rate limit.  Container healthchecks use
    ``/healthz``, which contacts nothing.
    """

    def __init__(
        self, pools: tuple[PoolPlan, ...], *, probe_by_default: bool, cache_seconds: float,
    ) -> None:
        self.pools = pools
        self.probe_by_default = probe_by_default
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[bool, float]] = {}
        self._locks = {pool.label: asyncio.Lock() for pool in pools}

    def probes(self, *, requested: bool) -> bool:
        """Whether this ``/readyz`` call may contact the upstream pools."""

        return requested or self.probe_by_default

    async def report(self, app: FastAPI, request_id: str, *, probe: bool) -> dict[str, str]:
        states = await asyncio.gather(*(self._state(app, pool, request_id, probe=probe) for pool in self.pools))
        return {pool.label: state for pool, state in zip(self.pools, states)}

    async def _state(self, app: FastAPI, pool: PoolPlan, request_id: str, *, probe: bool) -> str:
        if app.state.breakers[pool.label].state == OPEN:
            telemetry.UPSTREAM_READY.labels(pool.label).set(0)
            return "circuit_open"
        if not probe:
            return "unverified"
        cached = self._cache.get(pool.label)
        if cached is None or time.monotonic() >= cached[1]:
            async with self._locks[pool.label]:
                cached = self._cache.get(pool.label)
                if cached is None or time.monotonic() >= cached[1]:
                    ready = await self._probe(app, pool, request_id)
                    cached = (ready, time.monotonic() + self.cache_seconds)
                    self._cache[pool.label] = cached
                    telemetry.UPSTREAM_READY.labels(pool.label).set(1 if ready else 0)
        return "ready" if cached[0] else "not_ready"

    @staticmethod
    async def _probe(app: FastAPI, pool: PoolPlan, request_id: str) -> bool:
        settings: GatewaySettings = app.state.settings
        timeout = settings.readyz_probe_timeout_seconds
        started = time.perf_counter()
        try:
            probe = app.state.http.build_request(
                "GET",
                pool.upstream + pool.readiness_path,
                headers=_upstream_headers(settings, request_id),
                timeout=httpx.Timeout(timeout, connect=min(settings.connect_timeout_seconds, timeout)),
            )
            response = await app.state.http.send(probe)
        except httpx.HTTPError as error:
            # Never log the exception text: httpx can include the upstream URL.
            _gateway_stage(
                "stage_failure", stage="readiness", request_id=request_id, outcome="failure",
                route_label=pool_route_label(pool.label), error_class=type(error).__name__,
                refusal_reason="probe_network_error", duration_ms=int((time.perf_counter() - started) * 1000),
            )
            return False
        status = response.status_code
        await response.aclose()
        _gateway_stage(
            "stage_end", stage="readiness", request_id=request_id,
            outcome="success" if 200 <= status < 300 else "failure",
            route_label=pool_route_label(pool.label), http_status=status,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        return 200 <= status < 300


def _service_map(settings: GatewaySettings) -> dict[str, str]:
    services = {MEDMO_MODEL: "configured", EMBEDDING_MODEL: "configured", RERANKER_MODEL: "configured"}
    services[HYBRID_EMBEDDING_MODEL] = "configured" if settings.hybrid_embedding_url else "disabled"
    return services


def _upstream_client(
    settings: GatewaySettings, *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """The one upstream client.  Its pool follows ``GATEWAY_UPSTREAM_MAX_CONNECTIONS``.

    Unset keeps httpx's own limits exactly (the behaviour before the setting);
    set, the same number bounds open and kept-alive connections, so a burst
    reuses its TLS connections instead of reopening them (capacity plan
    2026-11-09).
    """

    limits: dict[str, httpx.Limits] = {}
    if settings.upstream_max_connections is not None:
        limits["limits"] = httpx.Limits(
            max_connections=settings.upstream_max_connections,
            max_keepalive_connections=settings.upstream_max_connections,
        )
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds, connect=settings.connect_timeout_seconds),
        follow_redirects=False,
        transport=transport,
        **limits,
    )


def create_app(settings: GatewaySettings | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    configured = settings

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_safe_namespace_logging("modal_gateway")
        suppress_unsafe_transport_loggers()
        active_settings = configured or GatewaySettings.from_env()
        _validate_worker_count(active_settings.expected_workers, active_settings.replicas, sys.argv)
        configure_observability_identity(
            service_name="model-gateway",
            environment=active_settings.environment,
        )
        app.state.settings = active_settings
        app.state.http = _upstream_client(active_settings, transport=transport)
        # Raises ValueError for any budget the replicas could jointly exceed.
        plan = plan_admission(active_settings)
        app.state.admission_plan = plan
        app.state.rate_limiter = FixedWindowRateLimiter(
            plan.rate_limit_per_minute, plan.rate_limit_interactive_reserve
        )
        app.state.body_read_limit = asyncio.Semaphore(active_settings.max_concurrent_body_reads)
        app.state.global_limit = asyncio.Semaphore(active_settings.max_inflight_requests)
        app.state.pools = {
            pool.label: PoolAdmission(
                pool,
                max_waiters=active_settings.pool_queue_max_waiters,
                wait_seconds=active_settings.pool_queue_wait_seconds,
                batch_retry_after=active_settings.batch_retry_after_seconds,
            )
            for pool in plan.pools
        }
        app.state.route_pools = {route: app.state.pools[label] for route, label in plan.route_pool}
        app.state.breakers = {
            label: CircuitBreaker(
                label,
                failure_threshold=active_settings.breaker_failure_threshold,
                open_seconds=active_settings.breaker_open_seconds,
                half_open_max_probes=active_settings.breaker_half_open_max_probes,
                close_successes=active_settings.breaker_close_successes,
            )
            for label in app.state.pools
        }
        app.state.tenant_labels = telemetry.TenantLabels()
        app.state.upstream_health = _UpstreamReadiness(
            plan.pools,
            probe_by_default=active_settings.readyz_probe_upstreams,
            cache_seconds=active_settings.readyz_cache_seconds,
        )
        # The admission plan, one line per pool: its capacity (count) and its
        # interactive reserve (kept); the rate limit as its own line.
        for pool in plan.pools:
            log_metric(
                "medmo_gateway", stage="admission", provider="gateway", transition="admission_plan",
                route_label=pool_route_label(pool.label), count=pool.capacity, kept=pool.interactive_reserve,
                attempts=plan.replicas,
            )
        log_metric(
            "medmo_gateway", stage="admission", provider="gateway", transition="admission_plan",
            route_label="rate_limit_per_minute", count=plan.rate_limit_per_minute,
            kept=plan.rate_limit_interactive_reserve,
        )
        app.state.medmo_readiness = _MedMoReadinessGate()
        app.state.replay_store = None
        try:
            if active_settings.service_auth_mode == "signed":
                try:
                    from raven_service_auth.service_auth import ServiceAuthSettings
                    from .service_auth import open_shared_replay_store, verify_gateway_startup

                    app.state.service_auth_settings = ServiceAuthSettings.from_environment()
                    if (
                        app.state.service_auth_settings.mode != "signed"
                        or app.state.service_auth_settings.environment != active_settings.environment
                    ):
                        raise RuntimeError("gateway service auth environment is inconsistent")
                    await verify_gateway_startup(app.state.service_auth_settings)
                    if active_settings.replay_store_shared:
                        app.state.replay_store = open_shared_replay_store(app.state.service_auth_settings)
                except Exception as exc:
                    raise RuntimeError("signed gateway service authentication is unavailable") from exc
                app.state.service_auth_site = active_settings.service_auth_site
            else:
                app.state.service_auth_settings = None
                app.state.service_auth_site = None
            yield
        finally:
            if app.state.replay_store is not None:
                await app.state.replay_store.close()
            await app.state.http.aclose()

    app = FastAPI(title="Modal Model Gateway", version="1.1.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(_GatewayRequestContextMiddleware)

    async def require_api_key(request: Request) -> None:
        if request.app.state.settings.service_auth_mode == "signed":
            from .service_auth import verify_gateway_request

            request.state.api_key_id = await verify_gateway_request(request)
        else:
            key_id = _authenticated_api_key_id(
                request.headers.getlist("authorization"), request.app.state.settings.api_keys
            )
            if key_id is None:
                _note_refusal(request, "unauthenticated")
                raise _error(401, "Invalid API key", "authentication_error", headers={"WWW-Authenticate": "Bearer"})
            request.state.api_key_id = key_id
        # Correlation headers carry no authorization.  They become eligible as
        # an optional parent only after the service signature or Bearer key was
        # accepted; malformed values simply begin a fresh trace.
        try:
            correlation = trusted_trace_fields(request.headers)
            if correlation.get("request_id"):
                request.state.request_id = correlation.pop("request_id")
            span = start_observability_span(
                "gateway_request",
                traceparent=validate_traceparent(request.headers.get("traceparent")),
                request_id=request.state.request_id,
                **correlation,
            )
        except Exception:
            # Telemetry must never reject a valid model request.  The lifespan
            # still pins the required dependencies for normal deployments.
            return
        request.state.gateway_observability_span = span

    async def throttle(request: Request, _: None = Depends(require_api_key)) -> None:
        # Parsed only after authentication: an unauthenticated caller learns
        # nothing about the priority contract.
        try:
            priority = parse_priority(request.headers.getlist(PRIORITY_HEADER))
        except ValueError:
            raise _error(
                400, "X-RAG-Priority must be exactly 'interactive' or 'batch'", "invalid_request_error"
            ) from None
        request.state.priority = priority
        request.state.tenant_label = request.app.state.tenant_labels.label(request.state.api_key_id)
        retry_after = await request.app.state.rate_limiter.check(request.state.api_key_id, priority)
        if retry_after is not None:
            pool = request.app.state.route_pools.get(PATH_ROUTE.get(request.url.path, ""))
            telemetry.ADMISSION_REFUSALS.labels(
                pool.label if pool is not None else telemetry.NO_POOL, priority, "rate_limit"
            ).inc()
            _note_refusal(request, "rate_limit")
            raise _admission_error(429, "Rate limit exceeded", retry_after=str(retry_after))

    @app.get("/healthz", include_in_schema=False)
    async def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readiness(request: Request) -> JSONResponse:
        """Ready only when every pool's upstream model is verified (or unverifiable) and its circuit is not open.

        Shallow by default: no upstream is contacted unless
        ``GATEWAY_READYZ_PROBE_UPSTREAMS=true`` or the caller asks explicitly
        with ``?probe=upstream`` (the wake-on-open path).  Any other ``probe``
        value is refused, so a typo can neither wake Modal nor pass silently.
        """

        requested = request.query_params.getlist(READYZ_PROBE_PARAMETER)
        if requested not in ([], [READYZ_PROBE_UPSTREAM]):
            raise _error(400, "probe must be exactly 'upstream'", "invalid_request_error")
        health: _UpstreamReadiness = app.state.upstream_health
        probe = health.probes(requested=bool(requested))
        states = await health.report(app, request.state.request_id, probe=probe)
        ready = all(state in {"ready", "unverified"} for state in states.values())
        return JSONResponse(
            {
                "status": "ready" if ready else "not_ready",
                "verified": probe,
                "pools": {
                    label: {"upstream": state, "circuit": app.state.breakers[label].state}
                    for label, state in states.items()
                },
                "services": _service_map(app.state.settings),
            },
            status_code=200 if ready else 503,
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(scrape_registry()), media_type=CONTENT_TYPE_LATEST)

    @app.get("/health")
    async def health(_: None = Depends(throttle)) -> dict[str, object]:
        """Authenticated liveness plus passive circuit state; it never contacts an upstream."""

        circuits = {label: breaker.state for label, breaker in app.state.breakers.items()}
        return {
            "status": "ok" if all(state != OPEN for state in circuits.values()) else "degraded",
            "services": _service_map(app.state.settings),
            "pools": {label: {"circuit": state} for label, state in circuits.items()},
        }

    @app.get("/v1/models")
    async def models(_: None = Depends(throttle)) -> dict[str, object]:
        models = [
            {"id": MEDMO_MODEL, "object": "model", "owned_by": "modal"},
            {"id": EMBEDDING_MODEL, "object": "model", "owned_by": "modal"},
            {"id": RERANKER_MODEL, "object": "model", "owned_by": "modal"},
        ]
        if app.state.settings.hybrid_embedding_url:
            models.append({"id": HYBRID_EMBEDDING_MODEL, "object": "model", "owned_by": "modal"})
        return {"object": "list", "data": models}

    async def relay_json(
        request: Request,
        service: str,
        upstream_url: str,
        body: dict[str, Any],
        *,
        retry_upstream_503: bool = True,
        require_medmo_readiness: bool = False,
    ) -> Response:
        pool_label = _pool_for(request, service).label
        permit = _breaker_admit(request, service)
        global_wait_started = time.perf_counter()
        try:
            await asyncio.wait_for(request.app.state.global_limit.acquire(), timeout=0.05)
        except TimeoutError:
            permit.cancel()
            _gateway_stage(
                "stage_failure", stage="admission", request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                error_class="TimeoutError",
            )
            _global_capacity_refused(request, service)
            raise _admission_error(429, "Gateway is at capacity; retry shortly", retry_after="1") from None
        except BaseException:
            permit.cancel()
            raise
        semaphore: PoolSlot | None = None
        try:
            global_wait_ms = int((time.perf_counter() - global_wait_started) * 1000)
            service_wait_started = time.perf_counter()
            try:
                semaphore = await _acquire(request, service)
            except HTTPException:
                _gateway_stage(
                    "stage_failure", stage="admission", request_id=request.state.request_id,
                    outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                    error_class="HTTPException",
                )
                raise
            _gateway_stage(
                "stage_end", stage="admission", request_id=request.state.request_id,
                outcome="success", duration_ms=global_wait_ms + int((time.perf_counter() - service_wait_started) * 1000),
            )
            try:
                if require_medmo_readiness:
                    await request.app.state.medmo_readiness.ensure_ready(request)
                upstream = await _post_with_cold_start_retry(
                    request, service, upstream_url, body, retry_upstream_503=retry_upstream_503
                )
            except HTTPException as error:
                raise _upstream_failure(request, permit, pool_label, error) from None
            if _upstream_failed(upstream):
                permit.failure()
            else:
                permit.success()
            if 200 <= upstream.status_code < 300:
                telemetry.record_usage(
                    tenant=request.state.tenant_label,
                    route=SERVICE_ROUTE[service],
                    usage=telemetry.usage_from_json_body(upstream.content, upstream.headers.get("content-type")),
                )
            return Response(content=upstream.content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"), headers=_relayed_refusal_headers(upstream))
        finally:
            # No-op when already settled; otherwise this request produced no
            # upstream outcome (refused or cancelled).
            permit.cancel()
            if semaphore:
                _release(semaphore, service)
            request.app.state.global_limit.release()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, _: None = Depends(throttle)) -> Response:
        body = await _json_body(request)
        if SERVER_ONLY_CHAT_FIELDS & set(body):
            raise _error(400, "custom logit processors are set by the model server only", "invalid_request_error")
        _validate_chat_image_payload(request, body)
        if body.setdefault("model", MEDMO_MODEL) != MEDMO_MODEL:
            raise _model_error(MEDMO_MODEL)
        url = request.app.state.settings.medmo_url + "/v1/chat/completions"
        if not body.get("stream"):
            # A model-side 503 cannot prove the request did not begin
            # generation. Returning it once lets the durable dispatcher mark
            # the job uncertain instead of replaying a medical answer.
            return await relay_json(
                request,
                MEDMO_MODEL,
                url,
                body,
                retry_upstream_503=False,
                require_medmo_readiness=True,
            )
        received = time.monotonic()
        pool_label = _pool_for(request, MEDMO_MODEL).label
        breaker: CircuitBreaker = request.app.state.breakers[pool_label]
        permit = _breaker_admit(request, MEDMO_MODEL)
        global_wait_started = time.perf_counter()
        try:
            await asyncio.wait_for(request.app.state.global_limit.acquire(), timeout=0.05)
            global_wait_ms = int((time.perf_counter() - global_wait_started) * 1000)
        except TimeoutError:
            permit.cancel()
            _global_capacity_refused(request, MEDMO_MODEL)
            _gateway_stage(
                "stage_failure", stage="admission", request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                error_class="TimeoutError", refusal_reason="gateway_capacity", route_label=ROUTE_CHAT,
            )
            raise _admission_error(429, "Gateway is at capacity; retry shortly", retry_after="1") from None
        except BaseException:
            permit.cancel()
            raise
        semaphore: PoolSlot | None = None
        try:
            service_wait_started = time.perf_counter()
            try:
                semaphore = await _acquire(request, MEDMO_MODEL)
            except HTTPException:
                _gateway_stage(
                    "stage_failure", stage="admission", request_id=request.state.request_id,
                    outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                    error_class="HTTPException", route_label=ROUTE_CHAT,
                    refusal_reason=getattr(request.state, "refusal_reason", None),
                    lock_wait_ms=global_wait_ms,
                    queue_wait_ms=int((time.perf_counter() - service_wait_started) * 1000),
                )
                raise
            service_wait_ms = int((time.perf_counter() - service_wait_started) * 1000)
            _gateway_stage(
                "stage_end", stage="admission", request_id=request.state.request_id,
                outcome="success", duration_ms=global_wait_ms + service_wait_ms,
                route_label=ROUTE_CHAT, lock_wait_ms=global_wait_ms, queue_wait_ms=service_wait_ms,
            )
            try:
                await request.app.state.medmo_readiness.ensure_ready(request)
            except HTTPException as error:
                # ``ensure_ready`` logged its own not-dispatched readiness line.
                raise _upstream_failure(request, permit, pool_label, error) from None
            stream_started = time.perf_counter()
            try:
                upstream = await _post_with_cold_start_retry(
                    request, MEDMO_MODEL, url, body, stream=True, retry_upstream_503=False
                )
            except HTTPException as error:
                raise _upstream_failure(request, permit, pool_label, error) from None
            if upstream.status_code >= 400:
                if _upstream_failed(upstream):
                    permit.failure()
                else:
                    permit.success()
                content = await upstream.aread()
                await upstream.aclose()
                _release(semaphore, MEDMO_MODEL)
                request.app.state.global_limit.release()
                return Response(content=content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"), headers=_relayed_refusal_headers(upstream))
            # Response headers arrived with 2xx: the upstream is serving.  A
            # later transport error is reported to the breaker by the meter.
            permit.success()
        except BaseException:
            # BaseException, not Exception: a client cancelled while queued
            # for a pool slot or awaiting readiness must still give back the
            # global slot, the pool slot and any half-open trial permit.
            permit.cancel()
            if semaphore:
                _release(semaphore, MEDMO_MODEL)
            request.app.state.global_limit.release()
            raise

        meter = telemetry.StreamMeter(
            origin=received,
            pool=pool_label,
            priority=_priority(request),
            tenant=request.state.tenant_label,
            route=ROUTE_CHAT,
            on_transport_failure=breaker.record_failure,
        )

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in _timed_upstream_stream(
                    upstream=upstream,
                    semaphore=semaphore,
                    service=MEDMO_MODEL,
                    request_id=request.state.request_id,
                    stream_started=stream_started,
                    meter=meter,
                ):
                    yield chunk
            finally:
                request.app.state.global_limit.release()
        return StreamingResponse(stream(), status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "text/event-stream"))

    @app.post("/v1/embeddings")
    async def embeddings(request: Request, _: None = Depends(throttle)) -> Response:
        body = await _json_body(request)
        if body.setdefault("model", EMBEDDING_MODEL) != EMBEDDING_MODEL:
            raise _model_error(EMBEDDING_MODEL)
        return await relay_json(request, EMBEDDING_MODEL, request.app.state.settings.embedding_url + "/v1/embeddings", body)

    @app.post("/v1/rerank")
    async def rerank(request: Request, _: None = Depends(throttle)) -> Response:
        body = await _json_body(request)
        if body.setdefault("model", RERANKER_MODEL) != RERANKER_MODEL:
            raise _model_error(RERANKER_MODEL)
        return await relay_json(request, RERANKER_MODEL, request.app.state.settings.reranker_url + "/v1/rerank", body)

    @app.post("/v1/hybrid/embeddings")
    async def hybrid_embeddings(request: Request, _: None = Depends(throttle)) -> Response:
        settings = request.app.state.settings
        if not settings.hybrid_embedding_url:
            raise _error(503, "Hybrid embeddings are not configured", "service_unavailable")
        body = await _json_body(request)
        if body.setdefault("model", HYBRID_EMBEDDING_MODEL) != HYBRID_EMBEDDING_MODEL:
            raise _model_error(HYBRID_EMBEDDING_MODEL)
        return await relay_json(
            request,
            HYBRID_EMBEDDING_MODEL,
            settings.hybrid_embedding_url + "/v1/hybrid/embeddings",
            body,
        )

    @app.post("/v1/gpu/scale")
    async def gpu_scale(request: Request, _: None = Depends(throttle)) -> Response:
        """Relay a backlog scale-out hint to the GPU app (plan 2026-11-10, phase 3.2).

        Signed like every model route; the body is ``{"min_containers": n,
        "ttl_seconds": t}`` and the Modal function clamps ``n`` itself.  No
        student data crosses this route.
        """

        settings = request.app.state.settings
        if not settings.gpu_scale_url:
            raise _error(503, "GPU scale-out is not configured", "service_unavailable")
        body = await _json_body(request)
        wanted, ttl = body.get("min_containers"), body.get("ttl_seconds")
        if (
            isinstance(wanted, bool) or not isinstance(wanted, int) or not 0 <= wanted <= 10
            or isinstance(ttl, bool) or not isinstance(ttl, int) or not 30 <= ttl <= 1800
        ):
            raise _error(400, "min_containers must be 0..10 and ttl_seconds 30..1800", "invalid_request_error")
        request_id = getattr(request.state, "request_id", "") or ""
        started = time.monotonic()
        try:
            upstream = await request.app.state.http.post(
                settings.gpu_scale_url,
                json={"min_containers": wanted, "ttl_seconds": ttl},
                headers=_web_function_headers(settings, request_id),
                timeout=httpx.Timeout(20.0, connect=10.0),
            )
        except httpx.HTTPError as error:
            log_metric(
                "stage_failure", stage="upstream_response", provider="gateway", error_class=type(error).__name__,
                error_code="gpu_scale_unreachable", duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise _error(502, "GPU scale-out is unreachable", "upstream_error") from None
        accepted = upstream.status_code == 200
        log_metric(
            "stage_end", stage="upstream_response", provider="gateway", http_status=upstream.status_code,
            outcome="success" if accepted else "failure", count=wanted,
            duration_ms=int((time.monotonic() - started) * 1000),
            **({} if accepted else {"error_code": "gpu_scale_refused"}),
        )
        if upstream.status_code != 200:
            raise _error(502, "GPU scale-out was refused", "upstream_error")
        return JSONResponse(upstream.json())

    return app


app = create_app()
