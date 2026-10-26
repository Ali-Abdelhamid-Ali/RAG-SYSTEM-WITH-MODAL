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
import json
import logging
import os
import secrets
import ssl
import struct
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders

from contracts.assistant_v2.models import ErrorCode, Refusal
from contracts.assistant_v2.rules import canonical_json
from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.schedule.state import ClosedHoursRefusal, closed_hours
from scr.observability import (
    configure_observability_identity,
    configure_safe_namespace_logging,
    current_correlation_context,
    log_metric,
    start_observability_span,
    suppress_unsafe_transport_loggers,
    validate_traceparent,
)

from . import telemetry
from .acceptance import CanaryUnreachable, GatewayAcceptance
from .admission import (
    OPEN,
    AdmissionRefused,
    BreakerPermit,
    CircuitBreaker,
    FixedWindowRateLimiter,
    PoolAdmission,
    PoolSlot,
    parse_priority,
)
from .config import (
    FALLBACK_GRACEFUL_ERROR,
    MAX_CHAT_IMAGE_ASPECT_RATIO,
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_IMAGE_PIXELS,
    PRIORITY_HEADER,
    PRIORITY_INTERACTIVE,
    ROUTE_CHAT,
    ROUTE_EMBEDDING,
    ROUTE_HYBRID,
    ROUTE_RERANK,
    GatewaySettings,
    PoolPlan,
    plan_admission,
)
from .permits import consume_at_dispatch, parse_inference_json, seal_result, validate_before_readiness, validate_envelope
from .retrieval_policy import validate_cloud_request
from .wake import route as wake_route

LOGGER = logging.getLogger("modal_gateway")
MEDMO_MODEL = "medmo-8b-fp8"
EMBEDDING_MODEL = "bge-m3"
RERANKER_MODEL = "bge-reranker-v2-m3"


def _deployment_evidence():
    try:
        manifest = load_manifest()
        manifest.require_ready()
    except ValueError:
        return {'deployment': None}
    fields = ('app_name', 'deployment_id', 'workspace', 'model_id', 'content_manifest_sha256',
              'tokenizer_sha256', 'image_digest', 'template_digest', 'policy_version', 'policy_digest',
              'compute_region', 'routing_region', 'gpu', 'approval_version', 'cold_start_policy', 'cold_start_approval_version',
              'min_containers', 'max_containers',
              'buffer_containers', 'target_concurrency', 'max_concurrency')
    return {'deployment': {key: (manifest.runtime_image_digest if key == 'image_digest' else getattr(manifest, key)) for key in fields}}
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


class _AllocationRefused(HTTPException):
    """The paid-call guard refused.  Not an upstream failure: no breaker event."""


class _CanaryTransportFailed(HTTPException):
    """One exact job entered the injected unreachable transport."""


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
    return FALLBACK_HANDLERS[policy](error)


def _failure_reason(status_code: int) -> str:
    return {503: "not_ready", 504: "retry_deadline"}.get(status_code, "upstream_unreachable")


def _upstream_failure(request: Request, permit: BreakerPermit, pool_label: str, error: HTTPException) -> HTTPException:
    """Classify a gateway-raised error after admission and return what to raise.

    A paid-call refusal and any 4xx are not upstream failures.  Every other
    5xx the gateway raises here -- unreachable upstream, retry deadline,
    generation readiness refused -- is one breaker failure and goes through
    the fallback policy.
    """

    if isinstance(error, (_AllocationRefused, _CanaryTransportFailed)) or error.status_code < 500:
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
    }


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
        parsed = parse_inference_json(body) if request.url.path == '/v1/chat/completions' else json.loads(body)
    except (TypeError, ValueError, RecursionError):
        raise _error(400, "Request body must be JSON", "invalid_request_error") from None
    if not isinstance(parsed, dict):
        raise _error(400, "Request body must be an object", "invalid_request_error")
    return parsed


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
    if image_count > 1:
        raise _error(400, "Only one image is supported", "invalid_request_error")
    raw_bytes = request.state.gateway_raw_body_bytes
    generic_limit = request.app.state.settings.max_request_bytes
    if raw_bytes > generic_limit:
        # Base64 contains ASCII only and is not escaped in JSON, so removing its
        # exact character count leaves every non-image byte in the raw envelope.
        non_image_bytes = raw_bytes - encoded_image_bytes
        if image_count != 1 or non_image_bytes > generic_limit:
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
            _gateway_stage(
                "stage_end" if status_code < 400 else "stage_failure",
                stage="http_request", request_id=state["request_id"],
                outcome="success" if status_code < 400 else "failure",
                duration_ms=duration_ms, http_status=status_code,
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


# The complete, closed vocabulary of things a paid-call reservation is charged
# for.  These strings are the suffix of the allocation ledger's ``attempt_id``
# and the value of the ``charge`` metric label, so both stay bounded and
# neither can ever carry caller input.
#
# Why exactly two
# ---------------
# ``cold_start_retry_max_attempts`` lets one *logical* gateway operation make
# up to ``N`` upstream requests when it lands on a cold Modal container.  The
# allocation ledger prices **per HTTP call**, so a per-attempt reservation
# charged that one operation up to ``N`` units -- on a nearly exhausted budget
# a single student-visible embedding could consume the category cap and then
# make the guard refuse legitimate dispatch.  Charging once and retrying ``N``
# times is the opposite error: it prices a real cold start, which is the most
# expensive event on this stack, at zero.
#
# The accounting policy is therefore *two* charges per logical operation, and
# at most two however many attempts are made:
#
# * ``DISPATCH_CHARGE`` -- the operation itself.  Charged once, before the
#   first upstream request is built.
# * ``COLD_START_CHARGE`` -- the container boot the first upstream 503 proved
#   is happening.  Charged once, before the first *retry* is dispatched, and
#   never again however many further attempts the backoff window allows.
#
# This matches what Modal actually bills.  A 503 means the container is
# starting; the retries that follow all attach to **one** boot, and that boot
# is the paid event a per-call ledger otherwise cannot see at all.  Attempts
# three onwards add no new paid event, so they add no unit.
DISPATCH_CHARGE = "dispatch"
COLD_START_CHARGE = "cold-start"
PAID_CHARGES = (DISPATCH_CHARGE, COLD_START_CHARGE)

PAID_RESERVATIONS = Counter(
    "gateway_paid_reservations_total",
    "Allocation units committed before a paid Modal dispatch",
    ("service", "charge"),
)


def _evaluation_allocation(request: Request, service: str, *, charge: str | None = None) -> None:
    """Server-owned classification and non-refundable reservation before transport.

    ``charge`` selects what is being paid for, drawn from ``PAID_CHARGES``.
    ``None`` revalidates the approved allocation without reserving anything,
    which is what a loop pass needs when its unit has already been committed.

    Each charge is committed **at most once per request**, keyed on
    ``request.state.evaluation_charges``.  That is not a refund and not a
    discount: it is the statement that a retry of the same logical operation
    after an upstream 503 is not a new unit of work, because the cold container
    did not serve the first attempt.  ``reserve_allocation_call`` rejects a
    duplicate ``attempt_id`` outright, so the set is also what keeps a repeated
    call from turning into a refusal.

    Enforcement is unchanged and unconditional: every refusal becomes a 503 and
    no caller may dispatch past it, the commitment precedes the call it pays
    for, and nothing here ever removes or lowers a committed row.
    """
    if not getattr(request.app.state, "evaluation_budget_enabled", False):
        return
    from scr.stores.library.evaluation_budget import (  # noqa: PLC0415 -- optional budget adapter
        BudgetRefused,
        approved_allocation,
        require_configured_v2_budget,
        reserve_allocation_call,
    )
    try:
        path = require_configured_v2_budget()
        policy = os.environ.get("RAVEN_EVALUATION_POLICY_DIGEST", "")
        allocation, _ = approved_allocation(path, policy_digest=policy)
        if charge is None:
            return
        if charge not in PAID_CHARGES:
            raise BudgetRefused("unknown paid charge")
        if service == MEDMO_MODEL:
            category = "auxiliary" if request.state.api_key_id in allocation["auxiliary_key_ids"] else "answer"
        elif service == RERANKER_MODEL:
            category = "rerank"
        elif service in {EMBEDDING_MODEL, HYBRID_EMBEDDING_MODEL}:
            category = "embedding"
        else:
            raise BudgetRefused("unknown paid service category")
        charged = getattr(request.state, "evaluation_charges", None)
        if charged is None:
            charged = set()
            request.state.evaluation_charges = charged
        if charge in charged:
            return
        reserve_allocation_call(
            path, category=category, attempt_id=f"{request.state.request_id}:{charge}", policy_digest=policy
        )
        charged.add(charge)
    except (BudgetRefused, OSError, ValueError, TypeError, KeyError):
        raise _AllocationRefused(
            status_code=503,
            detail={"error": {"message": "Evaluation allocation does not permit dispatch", "type": "service_unavailable"}},
        ) from None
    PAID_RESERVATIONS.labels(service, charge).inc()


async def _post_with_cold_start_retry(
    request: Request,
    service: str,
    url: str,
    body: dict[str, Any],
    *,
    stream: bool = False,
    retry_upstream_503: bool = True,
) -> httpx.Response:
    """Retry only idempotent/non-generation upstream work after an explicit 503.

    Cost accounting follows the two-charge policy documented at
    ``DISPATCH_CHARGE``: this whole call is one logical operation and commits
    one unit for itself plus, at most, one for the cold start a 503 proved is
    running.  ``_evaluation_allocation`` is still consulted on *every* pass, so
    the approved allocation is revalidated before every upstream request even
    when that pass commits nothing new.
    """
    settings: GatewaySettings = request.app.state.settings
    deadline = _cold_start_monotonic() + settings.cold_start_retry_budget_seconds
    attempt = 0
    while True:
        remaining = deadline - _cold_start_monotonic()
        if remaining <= 0:
            raise _error(504, "Modal model service did not become ready before the retry deadline", "api_error")
        attempt += 1
        # Idempotent after the first pass: revalidates the allocation, commits
        # the operation's single dispatch unit exactly once.
        _evaluation_allocation(request, service, charge=DISPATCH_CHARGE)
        upstream_started = time.perf_counter()
        try:
            request_timeout = min(settings.request_timeout_seconds, remaining)
            built = request.app.state.http.build_request(
                "POST",
                url,
                json=body,
                headers=_upstream_headers(settings, request.state.request_id),
                # A per-request timeout replaces the client's defaults. Keep the
                # short connection limit while bounding read/write/pool time by
                # the remaining cold-start window.
                timeout=httpx.Timeout(request_timeout, connect=min(settings.connect_timeout_seconds, request_timeout)),
            )
            if service == MEDMO_MODEL:
                await consume_at_dispatch(request)
            observer = getattr(request.app.state, 'acceptance_controller', None)
            if service == MEDMO_MODEL and observer is not None:
                upstream = await observer.send(request.app.state.http, built,
                    envelope=request.state.generation_envelope, http_request_id=request.state.request_id, stream=stream)
            else:
                upstream = await request.app.state.http.send(built, stream=stream)
        except httpx.HTTPError as error:
            _gateway_stage(
                "stage_failure", stage="upstream_headers" if stream else "upstream_response",
                request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - upstream_started) * 1000),
                retry_count=attempt - 1, error_class=type(error).__name__,
            )
            # Do not log the exception text: httpx can include an upstream URL in it.
            # These fields are sufficient to correlate a failure without disclosing
            # an upstream endpoint, request body, or credentials.
            LOGGER.warning(
                "gateway_upstream_http_error service=%s request_id=%s attempt=%s error_class=%s upstream_duration_ms=%s",
                service,
                request.state.request_id,
                attempt,
                type(error).__name__,
                int((time.perf_counter() - upstream_started) * 1000),
            )
            UPSTREAM_REQUESTS.labels(service, "network_error").inc()
            if isinstance(error, CanaryUnreachable):
                raise _CanaryTransportFailed(502, 'Canary transport unreachable') from None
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
            )
            LOGGER.info(
                "gateway_upstream_response_headers service=%s request_id=%s attempt=%s stream=%s response_headers_elapsed_ms=%s status=%s",
                service,
                request.state.request_id,
                attempt,
                stream,
                int((time.perf_counter() - upstream_started) * 1000),
                upstream.status_code,
            )
            return upstream
        remaining = deadline - _cold_start_monotonic()
        if attempt >= settings.cold_start_retry_max_attempts or remaining <= 0:
            return upstream
        await upstream.aclose()
        # Committed before the retry it pays for, and only once: this is the
        # container boot, not a second unit of application work.  A refusal
        # here raises 503 and the retry is never dispatched -- the guard still
        # fails closed, and the upstream response is already released above so
        # the refusal cannot leak a connection.
        _evaluation_allocation(request, service, charge=COLD_START_CHARGE)
        COLD_START_RETRIES.labels(service).inc()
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
        """Wait for generation readiness, paying for it on the same two-charge policy.

        This probe is **not** free, and it is not silently free either.  A GET
        against a scaled-to-zero Modal container wakes it, and the boot is the
        most expensive event on this stack, so:

        * one ``DISPATCH_CHARGE`` is committed before the first probe can wake
          anything.  The generation POST that follows shares it rather than
          committing a second unit, because the probe and the POST are one
          logical operation from the student's point of view;
        * one ``COLD_START_CHARGE`` is committed before the first *retry*
          probe, which is the point at which a 503 or a transport failure has
          proved a boot is under way.

        Every later pass through the loop revalidates the allocation and
        commits nothing.  Before this, the loop reserved nothing at all: up to
        ``cold_start_retry_max_attempts`` upstream GETs could run against a
        single reserved unit, which is the under-counting this replaces.
        Failed readiness remains fully charged; there is no refund.
        """
        # Reserve before readiness can wake a paid container. Failed readiness
        # remains consumed; this is deliberately conservative.
        _evaluation_allocation(request, MEDMO_MODEL, charge=DISPATCH_CHARGE)
        settings: GatewaySettings = request.app.state.settings
        readiness_started = time.perf_counter()
        deadline = _cold_start_monotonic() + settings.cold_start_retry_budget_seconds
        attempt = 0
        health_http_total_ms = 0
        last_health_status: int | None = None
        saw_unavailable = False
        cycle_started: float | None = None
        cycle_ready = False
        last_health_error_class: str | None = None

        def log_not_dispatched(*, lock_wait_ms: int) -> None:
            """Record bounded health evidence without upstream details."""
            _gateway_stage(
                "stage_failure", stage="readiness", request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - readiness_started) * 1000),
                retry_count=max(0, attempt - 1), http_status=last_health_status,
                error_class=last_health_error_class, cache_hit=False,
                lock_wait_ms=lock_wait_ms, health_http_total_ms=health_http_total_ms,
            )
            LOGGER.info(
                "gateway_medmo_readiness request_id=%s outcome=not_dispatched readiness_total_ms=%s lock_wait_ms=%s health_attempts=%s health_http_total_ms=%s last_health_status=%s last_health_error_class=%s",
                request.state.request_id,
                int((time.perf_counter() - readiness_started) * 1000),
                lock_wait_ms,
                attempt,
                health_http_total_ms,
                last_health_status if last_health_status is not None else "none",
                last_health_error_class if last_health_error_class is not None else "none",
            )

        if _cold_start_monotonic() < self._ready_until:
            _gateway_stage(
                "stage_end", stage="readiness", request_id=request.state.request_id,
                outcome="success", duration_ms=0, retry_count=0, cache_hit=True,
                lock_wait_ms=0, health_http_total_ms=0,
            )
            LOGGER.info(
                "gateway_medmo_readiness request_id=%s cache_hit=true readiness_total_ms=0 lock_wait_ms=0 health_attempts=0 health_http_total_ms=0",
                request.state.request_id,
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
                LOGGER.info(
                    "gateway_medmo_readiness request_id=%s cache_hit=true readiness_total_ms=%s lock_wait_ms=%s health_attempts=0 health_http_total_ms=0",
                    request.state.request_id,
                    int((time.perf_counter() - readiness_started) * 1000),
                    lock_wait_ms,
                )
                return
            while True:
                # Revalidate the approved allocation before every probe. The
                # dispatch unit was committed above; this pass adds none.
                _evaluation_allocation(request, MEDMO_MODEL, charge=None)
                remaining = deadline - _cold_start_monotonic()
                if remaining <= 0:
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is still warming", retry_after="2")
                if attempt == 0:
                    cycle_started = time.perf_counter()
                    telemetry.WAKE_CYCLES.inc()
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
                    LOGGER.warning(
                        "gateway_medmo_preflight_http_error request_id=%s attempt=%s error_class=%s duration_ms=%s",
                        request.state.request_id,
                        attempt,
                        type(error).__name__,
                        http_duration_ms,
                    )
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_network_error").inc()
                    remaining = deadline - _cold_start_monotonic()
                    if (
                        self._is_retryable_preflight_error(error)
                        and attempt < settings.cold_start_retry_max_attempts
                        and remaining > 0
                    ):
                        # Pay for the boot this retry is waiting on, once,
                        # before the retry is dispatched. A refusal raises 503
                        # and no further probe is issued.
                        _evaluation_allocation(request, MEDMO_MODEL, charge=COLD_START_CHARGE)
                        COLD_START_RETRIES.labels(MEDMO_MODEL).inc()
                        await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))
                        continue
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is unavailable before dispatch", retry_after="2") from None
                status_code = response.status_code
                last_health_status = status_code
                saw_unavailable = saw_unavailable or status_code == 503
                duration_ms = int((time.perf_counter() - started) * 1000)
                health_http_total_ms += duration_ms
                await response.aclose()
                if 200 <= status_code < 300:
                    elapsed = max(0.0, time.perf_counter() - cycle_started)
                    cycle_ready = True
                    telemetry.READINESS_SECONDS.observe(elapsed)
                    if saw_unavailable:
                        telemetry.COLD_READY_SECONDS.observe(elapsed)
                    self._ready_until = _cold_start_monotonic() + settings.medmo_readiness_ttl_seconds
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_" + str(status_code)).inc()
                    _gateway_stage(
                        "stage_end", stage="readiness", request_id=request.state.request_id,
                        outcome="success", duration_ms=int((time.perf_counter() - readiness_started) * 1000),
                        retry_count=attempt - 1, http_status=status_code, cache_hit=False,
                        lock_wait_ms=lock_wait_ms, health_http_total_ms=health_http_total_ms,
                    )
                    LOGGER.info(
                        "gateway_medmo_preflight_ready request_id=%s attempt=%s status=%s duration_ms=%s",
                        request.state.request_id,
                        attempt,
                        status_code,
                        duration_ms,
                    )
                    LOGGER.info(
                        "gateway_medmo_readiness request_id=%s cache_hit=false readiness_total_ms=%s lock_wait_ms=%s health_attempts=%s health_http_total_ms=%s last_health_http_ms=%s",
                        request.state.request_id,
                        int((time.perf_counter() - readiness_started) * 1000),
                        lock_wait_ms,
                        attempt,
                        health_http_total_ms,
                        duration_ms,
                    )
                    return
                remaining = deadline - _cold_start_monotonic()
                if status_code != 503 or attempt >= settings.cold_start_retry_max_attempts or remaining <= 0:
                    UPSTREAM_REQUESTS.labels(MEDMO_MODEL, "health_" + str(status_code)).inc()
                    log_not_dispatched(lock_wait_ms=lock_wait_ms)
                    raise _admission_error(503, "Modal model service is still warming", retry_after="2")
                # The upstream 503 has proved a container is booting. Pay for
                # that boot once, before the retry probe, never per probe.
                _evaluation_allocation(request, MEDMO_MODEL, charge=COLD_START_CHARGE)
                COLD_START_RETRIES.labels(MEDMO_MODEL).inc()
                await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))
        finally:
            if cycle_started is not None and not cycle_ready:
                telemetry.WAKE_FAILURES.inc()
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
                except Exception:  # noqa: BLE001 -- telemetry failure must never release content or reject inference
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
                    LOGGER.info(
                        "gateway_stream_first_raw_byte service=%s request_id=%s first_raw_byte_elapsed_ms=%s",
                        service,
                        request_id,
                        first_raw_byte_ms,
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
                except Exception:  # noqa: BLE001 -- telemetry failure must never release content or reject inference
                    pass
            stream_elapsed_ms = int((time.perf_counter() - stream_started) * 1000)
            fields = [
                "gateway_stream_closed",
                f"service={service}",
                f"request_id={request_id}",
                f"transport_result={transport_result}",
                f"stream_elapsed_ms={stream_elapsed_ms}",
                f"first_raw_byte_elapsed_ms={first_raw_byte_ms if first_raw_byte_ms is not None else 'none'}",
                f"stream_bytes={byte_count}",
                f"stream_chunks={chunk_count}",
            ]
            if error_class is not None:
                fields.append(f"error_class={error_class}")
            _gateway_stage(
                "stage_end" if transport_result in {"closed", "consumer_closed"} else "stage_failure",
                stage="stream_closed", request_id=request_id,
                outcome="success" if transport_result == "closed" else ("cancelled" if transport_result in {"client_cancelled", "consumer_closed"} else "failure"),
                duration_ms=stream_elapsed_ms,
                bytes_received=byte_count, chunk_count=chunk_count,
                transport_result=transport_result if transport_result in {"closed", "consumer_closed", "stream_error", "close_error"} else "unknown",
                error_class=error_class,
            )
            LOGGER.info(" ".join(fields))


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
    rate limit -- and never while the evaluation allocation guard is enabled
    (a probe is not a ledgered dispatch).  Container healthchecks use
    ``/healthz``, which contacts nothing.
    """

    def __init__(
        self, pools: tuple[PoolPlan, ...], *, probe_by_default: bool, probe_permitted: bool, cache_seconds: float,
    ) -> None:
        self.pools = pools
        self.probe_by_default = probe_by_default
        self.probe_permitted = probe_permitted
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[bool, float]] = {}
        self._locks = {pool.label: asyncio.Lock() for pool in pools}

    def probes(self, *, requested: bool) -> bool:
        """Whether this ``/readyz`` call may contact the upstream pools."""

        return self.probe_permitted and (requested or self.probe_by_default)

    async def report(self, app: FastAPI, request_id: str, *, probe: bool) -> dict[str, str]:
        states = await asyncio.gather(*(self._state(app, pool, request_id, probe=probe) for pool in self.pools))
        return {pool.label: state for pool, state in zip(self.pools, states, strict=True)}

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
        telemetry.EXPLICIT_PROBES.inc()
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
            LOGGER.warning(
                "gateway_readyz_probe pool=%s outcome=error error_class=%s duration_ms=%s",
                pool.label, type(error).__name__, int((time.perf_counter() - started) * 1000),
            )
            return False
        status = response.status_code
        await response.aclose()
        LOGGER.info(
            "gateway_readyz_probe pool=%s status=%s duration_ms=%s",
            pool.label, status, int((time.perf_counter() - started) * 1000),
        )
        return 200 <= status < 300


def _service_map(settings: GatewaySettings) -> dict[str, str]:
    services = {MEDMO_MODEL: "disabled" if settings.generation_mode == "disabled" else "configured", EMBEDDING_MODEL: "configured", RERANKER_MODEL: "configured"}
    services[HYBRID_EMBEDDING_MODEL] = "configured" if settings.hybrid_embedding_url else "disabled"
    return services


def create_app(settings: GatewaySettings | None = None, *, transport: httpx.AsyncBaseTransport | None = None, permit_consumer=None, result_sealer=None) -> FastAPI:
    configured = settings
    retrieval_token = ''
    retrieval_proxy_token = ''

    async def _check_egress(outbound: httpx.Request) -> None:
        active = configured or GatewaySettings.from_env()
        try:
            active.validate_egress()
        except ValueError:
            raise httpx.RequestError('egress policy unavailable') from None
        generation_destinations = ({active.medmo_url + '/v1/chat/completions',
                                    active.medmo_url + active.medmo_readiness_path}
                                   if active.generation_mode == 'strict' else set())
        allowed = {base + suffix for base, suffix in (
            (active.embedding_url, '/v1/embeddings'), (active.reranker_url, '/v1/rerank'),
            (active.hybrid_embedding_url, '/v1/hybrid/embeddings'),
            (active.embedding_url, active.retrieval_readiness_path),
            (active.reranker_url, active.retrieval_readiness_path),
            (active.hybrid_embedding_url, active.retrieval_readiness_path)) if base} | generation_destinations
        if str(outbound.url) not in allowed:
            raise httpx.RequestError('egress destination refused')
        # Proxy credentials never leave toward local retrieval, even if a
        # disabled deployment's placeholder MEDMO_SERVER_URL is a local URL.
        cloud_retrieval = {base + suffix for backend, base, route in (
            (active.embedding_backend, active.embedding_url, '/v1/embeddings'),
            (active.reranker_backend, active.reranker_url, '/v1/rerank')) if backend == 'modal'
            for suffix in (route, active.retrieval_readiness_path)}
        if str(outbound.url) in cloud_retrieval:
            outbound.headers['authorization'] = 'Bearer ' + retrieval_proxy_token
            outbound.headers.pop('traceparent', None)
            outbound.headers.pop('tracestate', None)
        elif str(outbound.url) not in generation_destinations:
            outbound.headers.pop('authorization', None)
            if retrieval_token:
                outbound.headers['authorization'] = 'Bearer ' + retrieval_token
            if outbound.method == 'POST':
                priority = json.loads(outbound.content).get('priority', 'interactive')
                outbound.headers['x-retrieval-priority'] = priority
        if str(outbound.url).endswith('/v1/chat/completions'):
            outbound.headers.pop('traceparent', None)
            outbound.headers.pop('tracestate', None)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal retrieval_token, retrieval_proxy_token
        for flag in ('RAG_TRACE_EXPORT_ENABLED', 'LANGSMITH_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGCHAIN_TRACING'):
            if os.getenv(flag, '').strip().lower() in {'true', '1', 'yes', 'on'}:
                raise RuntimeError('profile_disabled')
        configure_safe_namespace_logging("modal_gateway")
        suppress_unsafe_transport_loggers()
        active_settings = configured or GatewaySettings.from_env()
        configure_observability_identity(
            service_name="model-gateway",
            environment=active_settings.environment,
        )
        active_settings.validate_egress()
        if 'modal' in {active_settings.reranker_backend, active_settings.embedding_backend}:
            retrieval_proxy_token = Path(os.environ['GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE']).read_text().strip()
            if len(retrieval_proxy_token) < 32 or not retrieval_proxy_token.isascii() or any(c.isspace() for c in retrieval_proxy_token):
                raise RuntimeError('retrieval proxy credential unavailable')
        app.state.retrieval_configuration = None
        if os.getenv('RETRIEVAL_TOKEN_FILE') or os.getenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE'):
            try:
                token_path = Path(os.environ['RETRIEVAL_TOKEN_FILE'])
                pins_path = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE'])
                if token_path.stat().st_size > 4096 or pins_path.stat().st_size > 65536:
                    raise ValueError
                retrieval_token = token_path.read_text().strip()
                if len(retrieval_token) < 32 or not retrieval_token.isascii() or any(c.isspace() for c in retrieval_token):
                    raise ValueError
                configuration = json.loads(pins_path.read_bytes())
                for role in ('embedding', 'reranker'):
                    if not isinstance(configuration[role], dict):
                        raise ValueError
                app.state.retrieval_configuration = configuration
            except (KeyError, OSError, ValueError, TypeError):
                raise RuntimeError('local retrieval configuration unavailable') from None
        app.state.settings = active_settings
        app.state.permit_consumer = permit_consumer
        app.state.result_sealer = result_sealer
        acceptance_file = os.getenv('ASSISTANT_GATEWAY_ACCEPTANCE_FILE')
        app.state.acceptance_controller = GatewayAcceptance(acceptance_file) if acceptance_file else None
        budget_flag = os.getenv("RAVEN_EVALUATION_BUDGET_V2_ENABLED", "false").lower()
        if budget_flag not in {"true", "false"}:
            raise RuntimeError("invalid evaluation budget enable flag")
        app.state.evaluation_budget_enabled = budget_flag == "true"
        if app.state.evaluation_budget_enabled:
            from scr.stores.library.evaluation_budget import require_configured_v2_budget  # noqa: PLC0415 -- optional budget adapter
            require_configured_v2_budget()
        app.state.http = httpx.AsyncClient(verify=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE")), timeout=httpx.Timeout(active_settings.request_timeout_seconds, connect=active_settings.connect_timeout_seconds), follow_redirects=False, transport=transport, trust_env=False, event_hooks={"request": [_check_egress]})
        # Raises ValueError for any budget the replicas could jointly exceed.
        plan = plan_admission(active_settings)
        app.state.admission_plan = plan
        app.state.rate_limiter = FixedWindowRateLimiter(
            plan.rate_limit_per_minute, plan.rate_limit_interactive_reserve
        )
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
            probe_permitted=not app.state.evaluation_budget_enabled,
            cache_seconds=active_settings.readyz_cache_seconds,
        )
        LOGGER.info(
            "gateway_admission_plan replicas=%s pools=%s rate_per_minute=%s rate_interactive_reserve=%s",
            plan.replicas,
            ";".join(
                f"{pool.label}:capacity={pool.capacity},reserve={pool.interactive_reserve},batch={pool.batch_ceiling}"
                for pool in plan.pools
            ),
            plan.rate_limit_per_minute,
            plan.rate_limit_interactive_reserve,
        )
        app.state.medmo_readiness = _MedMoReadinessGate()
        try:
            if active_settings.service_auth_mode == "signed":
                try:
                    from raven_service_auth.service_auth import ServiceAuthSettings  # noqa: PLC0415 -- standalone signed runtime dependency

                    from .service_auth import verify_gateway_startup  # noqa: PLC0415 -- signed runtime only

                    app.state.service_auth_settings = ServiceAuthSettings.from_environment()
                    if (
                        app.state.service_auth_settings.mode != "signed"
                        or app.state.service_auth_settings.environment != active_settings.environment
                    ):
                        raise RuntimeError("gateway service auth environment is inconsistent")
                    await verify_gateway_startup(app.state.service_auth_settings)
                except Exception as exc:
                    raise RuntimeError("signed gateway service authentication is unavailable") from exc
                app.state.service_auth_site = active_settings.service_auth_site
            else:
                app.state.service_auth_settings = None
                app.state.service_auth_site = None
            yield
        finally:
            await app.state.http.aclose()
            if getattr(app.state, "assistant_close", None):
                app.state.assistant_close()

    app = FastAPI(title="Modal Model Gateway", version="1.1.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    @app.exception_handler(HTTPException)
    async def typed_error(request, error):
        if getattr(request.app.state, 'settings', configured).service_auth_mode != 'signed':
            return JSONResponse({'detail': error.detail}, status_code=error.status_code, headers=error.headers)
        code = {400: ErrorCode.INVALID_CONTRACT, 401: ErrorCode.AUTH_INVALID, 403: ErrorCode.NOT_AUTHORIZED,
                404: ErrorCode.RETIRED_ROUTE, 410: ErrorCode.PERMIT_EXPIRED, 413: ErrorCode.SIZE_LIMIT,
                429: ErrorCode.BUDGET_EXCEEDED}.get(error.status_code, ErrorCode.UNAVAILABLE)
        body = Refusal(contract='assistant-v2', code=code, request_id=uuid.uuid4().hex,
                       retryable=code in {ErrorCode.PERMIT_EXPIRED, ErrorCode.BUDGET_EXCEEDED, ErrorCode.UNAVAILABLE})
        return Response(canonical_json(body.model_dump(mode='json')), status_code=error.status_code,
                        media_type='application/json', headers={**(error.headers or {}), 'Cache-Control': 'no-store'})

    app.add_middleware(_GatewayRequestContextMiddleware)

    app.state.wake_upstream_headers = _upstream_headers
    app.state.wake_allocate = lambda request: _evaluation_allocation(request, MEDMO_MODEL, charge=COLD_START_CHARGE)
    app.add_api_route("/v1/wake", wake_route, methods=["POST"], include_in_schema=False)

    async def require_api_key(request: Request) -> None:
        if request.app.state.settings.service_auth_mode == "signed":
            from .service_auth import verify_gateway_request  # noqa: PLC0415 -- signed runtime only

            request.state.api_key_id = await verify_gateway_request(request)
        else:
            key_id = _authenticated_api_key_id(
                request.headers.getlist("authorization"), request.app.state.settings.api_keys
            )
            if key_id is None:
                raise _error(401, "Invalid API key", "authentication_error", headers={"WWW-Authenticate": "Bearer"})
            request.state.api_key_id = key_id
        # Correlation headers carry no authorization.  They become eligible as
        # an optional parent only after the service signature or Bearer key was
        # accepted; malformed values simply begin a fresh trace.
        try:
            span = start_observability_span(
                "gateway_request",
                traceparent=validate_traceparent(request.headers.get("traceparent")),
                request_id=request.state.request_id,
            )
        except Exception:  # noqa: BLE001 -- telemetry failures are content-free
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
            raise _admission_error(429, "Rate limit exceeded", retry_after=str(retry_after))

    @app.get("/healthz", include_in_schema=False)
    async def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", include_in_schema=False)
    @app.get("/readyz", include_in_schema=False)
    async def readiness(request: Request) -> JSONResponse:
        """Ready only when every pool's upstream model is verified (or unverifiable) and its circuit is not open.

        Shallow by default: no upstream is contacted unless
        ``GATEWAY_READYZ_PROBE_UPSTREAMS=true`` or the caller asks explicitly
        with ``?probe=upstream`` (the wake-on-open path).  Any other ``probe``
        value is refused, so a typo can neither wake Modal nor pass silently.
        """

        requested = request.query_params.getlist(READYZ_PROBE_PARAMETER)
        if app.state.settings.wake_enabled and requested:
            # In min0 wake mode all paid readiness traffic must pass the
            # purpose-specific signed route, never a public health URL.
            raise _error(410, "Use authenticated wake readiness", "invalid_request_error")
        if requested not in ([], [READYZ_PROBE_UPSTREAM]):
            raise _error(400, "probe must be exactly 'upstream'", "invalid_request_error")
        if closed_hours():
            return JSONResponse(ClosedHoursRefusal(request_id=request.state.request_id).model_dump(mode='json'),
                                status_code=503, headers={'Cache-Control': 'no-store'})
        health: _UpstreamReadiness = app.state.upstream_health
        probe = False if app.state.settings.wake_enabled else health.probes(requested=bool(requested))
        states = await health.report(app, request.state.request_id, probe=probe)
        ready = all(state in {"ready", "unverified"} for state in states.values())
        return JSONResponse(
            {
                "status": "ready" if ready else "not_ready",
                "verified": probe,
                "generation": "enabled" if app.state.settings.generation_mode == "strict" else "disabled",
                "pools": {
                    label: {"upstream": state, "circuit": app.state.breakers[label].state}
                    for label, state in states.items()
                },
                "services": _service_map(app.state.settings),
                **(_deployment_evidence() if app.state.settings.generation_mode == 'strict' else {'deployment': None}),
            },
            status_code=200 if ready else 503,
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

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
        configuration = request.app.state.retrieval_configuration
        role = 'reranker' if service == RERANKER_MODEL else 'embedding'
        backend = request.app.state.settings.reranker_backend if role == 'reranker' else request.app.state.settings.embedding_backend
        if service != MEDMO_MODEL and (backend == 'modal' or 'cloud_approval' in body):
            body = validate_cloud_request(request, body, role)
        if service == RERANKER_MODEL and backend == 'modal':
            # A0: redispatch requires a fresh native text-rerank checkpoint.
            # The gateway cannot obtain one; return 503 to the trusted caller.
            retry_upstream_503 = False
        if service != MEDMO_MODEL and configuration is not None:
            pin = configuration['reranker' if service == RERANKER_MODEL else 'embedding']
            body = {**body, **pin, 'model': body['model'], 'priority': _priority(request)}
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
            if upstream.status_code >= 500:
                permit.failure()
            else:
                permit.success()
            if 200 <= upstream.status_code < 300:
                telemetry.record_usage(
                    tenant=request.state.tenant_label,
                    route=SERVICE_ROUTE[service],
                    usage=telemetry.usage_from_json_body(upstream.content, upstream.headers.get("content-type")),
                )
            if service == MEDMO_MODEL:
                if not 200 <= upstream.status_code < 300:
                    raise _error(upstream.status_code, 'Generation unavailable')
                # Seal only the bounded answer, never the OpenAI transport envelope.
                try:
                    upstream_body = upstream.json()
                    choice = upstream_body["choices"][0]
                    answer = choice["message"]["content"]
                    if not isinstance(answer, str) or not answer.strip():
                        raise ValueError
                except (KeyError, IndexError, TypeError, ValueError):
                    raise _error(503, "Generation response unavailable") from None
                usage = upstream_body.get('usage')
                usage = usage if isinstance(usage, dict) else {}

                def non_negative_int(value: object) -> int | None:
                    return value if type(value) is int and value >= 0 else None

                finish_reason = choice.get('finish_reason')
                finish_reason = finish_reason if isinstance(finish_reason, str) and len(finish_reason) <= 128 else None
                answer_bytes = answer.encode('utf-8')
                envelope = request.state.generation_envelope
                request.state.generation_provenance = {
                    'gateway_request_id': request.state.request_id, 'permit_id': envelope.permit.permit_id,
                    'model_id': envelope.manifest.pins.model_id, 'model_digest': envelope.manifest.pins.model_digest,
                    'deployment': envelope.manifest.deployment.model_dump(mode='json'),
                    'upstream_status': upstream.status_code,
                    # May be absent on Servers. Never invent a platform ID.
                    'execution_id': upstream.headers.get('x-university-execution-id') or upstream.headers.get('x-modal-call-id'),
                }
                _gateway_stage('generation_decoding', stage='generation', request_id=request.state.request_id,
                    outcome='success', finish_reason=finish_reason, prompt_tokens=non_negative_int(usage.get('prompt_tokens')),
                    completion_tokens=non_negative_int(usage.get('completion_tokens')), answer_chars=len(answer),
                    answer_bytes=len(answer_bytes), answer_sha256=hashlib.sha256(answer_bytes).hexdigest(),
                    max_tokens=body['max_tokens'], temperature=body['temperature'], top_p=body['top_p'], top_k=body['top_k'])
                sealed = await seal_result(request, answer_bytes)
                telemetry.SEALED_ANSWERS.inc()
                return JSONResponse(sealed, headers={"Cache-Control": "no-store"})
            return Response(content=upstream.content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"))
        finally:
            # No-op when already settled; otherwise this request produced no
            # upstream outcome (refused, cancelled or allocation-refused).
            permit.cancel()
            if semaphore:
                _release(semaphore, service)
            request.app.state.global_limit.release()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, _: None = Depends(throttle)) -> Response:
        body = await _json_body(request)
        body = validate_envelope(request, body)
        if request.app.state.settings.generation_mode == 'disabled':
            # Keep the permit unconsumed: no generation has started. The
            # authenticated refusal traverses the usual response and
            # evidence middleware, and the runner persists its failure state.
            telemetry.ADMISSION_REFUSALS.labels(telemetry.NO_POOL, request.state.priority, 'generation_disabled').inc()
            _gateway_stage('stage_failure', stage='admission', request_id=request.state.request_id,
                           outcome='failure', error_class='GenerationDisabled')
            LOGGER.info('gateway_generation_refused request_id=%s reason=generation_disabled permit=not_consumed',
                        request.state.request_id)
            refusal = Refusal(contract='assistant-v2', code=ErrorCode.UNAVAILABLE,
                              request_id=request.state.generation_envelope.request_id, retryable=False)
            return JSONResponse(refusal.model_dump(mode='json'), status_code=503,
                                headers={'Cache-Control': 'no-store', 'X-RAG-Dispatch-State': 'not-dispatched',
                                         'X-RAG-Refusal-Reason': 'generation_disabled'})
        validate_before_readiness(request)
        if closed_hours():
            refusal = ClosedHoursRefusal(request_id=request.state.generation_envelope.request_id)
            return JSONResponse(refusal.model_dump(mode='json'), status_code=503,
                                headers={'Cache-Control': 'no-store', 'X-RAG-Dispatch-State': 'not-dispatched',
                                         'X-RAG-Refusal-Reason': 'closed_hours'})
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
                error_class="TimeoutError",
            )
            LOGGER.info(
                "gateway_chat_admission request_id=%s outcome=not_dispatched stage=global global_wait_ms=%s",
                request.state.request_id,
                int((time.perf_counter() - global_wait_started) * 1000),
            )
            raise _admission_error(429, "Gateway is at capacity; retry shortly", retry_after="1") from None
        semaphore: PoolSlot | None = None
        try:
            service_wait_started = time.perf_counter()
            try:
                semaphore = await _acquire(request, MEDMO_MODEL)
            except HTTPException:
                _gateway_stage(
                    "stage_failure", stage="admission", request_id=request.state.request_id,
                    outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                    error_class="HTTPException",
                )
                LOGGER.info(
                    "gateway_chat_admission request_id=%s outcome=not_dispatched stage=service global_wait_ms=%s service_wait_ms=%s",
                    request.state.request_id,
                    global_wait_ms,
                    int((time.perf_counter() - service_wait_started) * 1000),
                )
                raise
            service_wait_ms = int((time.perf_counter() - service_wait_started) * 1000)
            _gateway_stage(
                "stage_end", stage="admission", request_id=request.state.request_id,
                outcome="success", duration_ms=global_wait_ms + service_wait_ms,
            )
            LOGGER.info(
                "gateway_chat_admission request_id=%s global_wait_ms=%s service_wait_ms=%s",
                request.state.request_id,
                global_wait_ms,
                service_wait_ms,
            )
            readiness_started = time.perf_counter()
            try:
                await request.app.state.medmo_readiness.ensure_ready(request)
            except HTTPException as error:
                LOGGER.info(
                    "gateway_medmo_readiness request_id=%s outcome=not_dispatched readiness_total_ms=%s",
                    request.state.request_id,
                    int((time.perf_counter() - readiness_started) * 1000),
                )
                raise _upstream_failure(request, permit, pool_label, error) from None
            stream_started = time.perf_counter()
            try:
                upstream = await _post_with_cold_start_retry(
                    request, MEDMO_MODEL, url, body, stream=True, retry_upstream_503=False
                )
            except HTTPException as error:
                raise _upstream_failure(request, permit, pool_label, error) from None
            if upstream.status_code >= 400:
                if upstream.status_code >= 500:
                    permit.failure()
                else:
                    permit.success()
                content = await upstream.aread()
                await upstream.aclose()
                _release(semaphore, MEDMO_MODEL)
                request.app.state.global_limit.release()
                return Response(content=content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"))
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

    return app


app = create_app()
