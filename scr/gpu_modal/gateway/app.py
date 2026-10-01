"""Hardened OpenAI-compatible gateway for the three independent Modal services."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders

from scr.observability import (
    configure_observability_identity,
    configure_safe_namespace_logging,
    current_correlation_context,
    log_metric,
    start_observability_span,
    suppress_unsafe_transport_loggers,
    validate_traceparent,
)

from .config import GatewaySettings

LOGGER = logging.getLogger("modal_gateway")
MEDMO_MODEL = "medmo-8b-fp8"
EMBEDDING_MODEL = "bge-m3"
RERANKER_MODEL = "bge-reranker-v2-m3"

REQUESTS = Counter("gateway_requests_total", "Gateway requests", ("route", "status"))
UPSTREAM_REQUESTS = Counter("gateway_upstream_requests_total", "Modal upstream requests", ("service", "status"))
COLD_START_RETRIES = Counter("gateway_cold_start_retries_total", "Retries after Modal 503", ("service",))
INFLIGHT = Gauge("gateway_inflight_requests", "Requests currently admitted", ("service",))
LATENCY = Histogram("gateway_request_duration_seconds", "Gateway request duration", ("route",))
DISPATCH_STATE_HEADER = "X-RAG-Dispatch-State"


class FixedWindowRateLimiter:
    """Small per-pod safety limit; enforce global limits at the edge/load balancer."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._buckets: dict[str, tuple[float, int]] = {}
        self._lock = asyncio.Lock()

    async def check(self, key_id: str) -> int | None:
        now = time.monotonic()
        async with self._lock:
            window_start, count = self._buckets.get(key_id, (now, 0))
            if now - window_start >= 60:
                window_start, count = now, 0
            if count >= self.limit:
                return max(1, int(60 - (now - window_start)))
            self._buckets[key_id] = (window_start, count + 1)
        return None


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


def _upstream_headers(settings: GatewaySettings, request_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.modal_proxy_token}", "X-Request-ID": request_id}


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
    limit = request.app.state.settings.max_request_bytes
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _error(413, "Request body is too large", "invalid_request_error")
        chunks.append(chunk)
    body = b"".join(chunks)
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        raise _error(400, "Request body must be JSON", "invalid_request_error") from None
    if not isinstance(parsed, dict):
        raise _error(400, "Request body must be an object", "invalid_request_error")
    return parsed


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
                configured = scope["app"].state.settings.max_request_bytes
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


async def _acquire(request: Request, service: str) -> asyncio.Semaphore:
    semaphore = request.app.state.service_limits[service]
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
    except TimeoutError:
        raise _admission_error(429, f"{service} is at capacity; retry shortly", retry_after="1") from None
    INFLIGHT.labels(service).inc()
    return semaphore


def _release(semaphore: asyncio.Semaphore, service: str) -> None:
    semaphore.release()
    INFLIGHT.labels(service).dec()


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
            raise _error(502, "Modal model service is unreachable") from None
        if upstream.status_code != 503 or not retry_upstream_503:
            UPSTREAM_REQUESTS.labels(service, str(upstream.status_code)).inc()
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
            UPSTREAM_REQUESTS.labels(service, "503").inc()
            return upstream
        await upstream.aclose()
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
                        settings.medmo_url + "/health",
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
                COLD_START_RETRIES.labels(MEDMO_MODEL).inc()
                await asyncio.sleep(min(2 ** (attempt - 1), 16, remaining))
        finally:
            self._lock.release()


async def _timed_upstream_stream(
    *,
    upstream: httpx.Response,
    semaphore: asyncio.Semaphore,
    service: str,
    request_id: str,
    stream_started: float,
) -> AsyncIterator[bytes]:
    """Relay bytes while recording transport timing without inspecting content.

    The first-byte value means the first non-empty raw SSE transport byte. It
    is not a model-token timestamp.  ``transport_result=closed`` only means
    the upstream stream closed cleanly; application code owns answer validity.
    """

    first_raw_byte_ms: int | None = None
    byte_count = 0
    chunk_count = 0
    transport_result = "closed"
    error_class: str | None = None
    try:
        async for chunk in upstream.aiter_raw():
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


def create_app(settings: GatewaySettings | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    configured = settings

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_safe_namespace_logging("modal_gateway")
        suppress_unsafe_transport_loggers()
        active_settings = configured or GatewaySettings.from_env()
        configure_observability_identity(
            service_name="model-gateway",
            environment=active_settings.environment,
        )
        app.state.settings = active_settings
        app.state.http = httpx.AsyncClient(timeout=httpx.Timeout(active_settings.request_timeout_seconds, connect=active_settings.connect_timeout_seconds), follow_redirects=False, transport=transport)
        app.state.rate_limiter = FixedWindowRateLimiter(active_settings.rate_limit_requests_per_minute)
        app.state.global_limit = asyncio.Semaphore(active_settings.max_inflight_requests)
        app.state.service_limits = {MEDMO_MODEL: asyncio.Semaphore(active_settings.max_inflight_chat), EMBEDDING_MODEL: asyncio.Semaphore(active_settings.max_inflight_embedding), RERANKER_MODEL: asyncio.Semaphore(active_settings.max_inflight_rerank)}
        app.state.medmo_readiness = _MedMoReadinessGate()
        try:
            if active_settings.service_auth_mode == "signed":
                try:
                    from raven_service_auth.service_auth import ServiceAuthSettings
                    from .service_auth import verify_gateway_startup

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
        except Exception:
            # Telemetry must never reject a valid model request.  The lifespan
            # still pins the required dependencies for normal deployments.
            return
        request.state.gateway_observability_span = span

    async def throttle(request: Request, _: None = Depends(require_api_key)) -> None:
        retry_after = await request.app.state.rate_limiter.check(request.state.api_key_id)
        if retry_after is not None:
            raise _admission_error(429, "Rate limit exceeded", retry_after=str(retry_after))

    @app.get("/healthz", include_in_schema=False)
    async def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readiness() -> dict[str, object]:
        return {"status": "ready", "services": {MEDMO_MODEL: "configured", EMBEDDING_MODEL: "configured", RERANKER_MODEL: "configured"}}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/health")
    async def health(_: None = Depends(throttle)) -> dict[str, object]:
        return {"status": "ok", "services": {MEDMO_MODEL: "configured", EMBEDDING_MODEL: "configured", RERANKER_MODEL: "configured"}}

    @app.get("/v1/models")
    async def models(_: None = Depends(throttle)) -> dict[str, object]:
        return {"object": "list", "data": [{"id": MEDMO_MODEL, "object": "model", "owned_by": "modal"}, {"id": EMBEDDING_MODEL, "object": "model", "owned_by": "modal"}, {"id": RERANKER_MODEL, "object": "model", "owned_by": "modal"}]}

    async def relay_json(
        request: Request,
        service: str,
        upstream_url: str,
        body: dict[str, Any],
        *,
        retry_upstream_503: bool = True,
        require_medmo_readiness: bool = False,
    ) -> Response:
        global_wait_started = time.perf_counter()
        try:
            await asyncio.wait_for(request.app.state.global_limit.acquire(), timeout=0.05)
        except TimeoutError:
            _gateway_stage(
                "stage_failure", stage="admission", request_id=request.state.request_id,
                outcome="failure", duration_ms=int((time.perf_counter() - global_wait_started) * 1000),
                error_class="TimeoutError",
            )
            raise _admission_error(429, "Gateway is at capacity; retry shortly", retry_after="1") from None
        semaphore: asyncio.Semaphore | None = None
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
            if require_medmo_readiness:
                await request.app.state.medmo_readiness.ensure_ready(request)
            upstream = await _post_with_cold_start_retry(
                request, service, upstream_url, body, retry_upstream_503=retry_upstream_503
            )
            return Response(content=upstream.content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"))
        finally:
            if semaphore:
                _release(semaphore, service)
            request.app.state.global_limit.release()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, _: None = Depends(throttle)) -> Response:
        body = await _json_body(request)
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
        global_wait_started = time.perf_counter()
        try:
            await asyncio.wait_for(request.app.state.global_limit.acquire(), timeout=0.05)
            global_wait_ms = int((time.perf_counter() - global_wait_started) * 1000)
        except TimeoutError:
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
        semaphore: asyncio.Semaphore | None = None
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
            except HTTPException:
                LOGGER.info(
                    "gateway_medmo_readiness request_id=%s outcome=not_dispatched readiness_total_ms=%s",
                    request.state.request_id,
                    int((time.perf_counter() - readiness_started) * 1000),
                )
                raise
            stream_started = time.perf_counter()
            upstream = await _post_with_cold_start_retry(
                request, MEDMO_MODEL, url, body, stream=True, retry_upstream_503=False
            )
            if upstream.status_code >= 400:
                content = await upstream.aread()
                await upstream.aclose()
                _release(semaphore, MEDMO_MODEL)
                request.app.state.global_limit.release()
                return Response(content=content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"))
        except Exception:
            if semaphore:
                _release(semaphore, MEDMO_MODEL)
            request.app.state.global_limit.release()
            raise

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in _timed_upstream_stream(
                    upstream=upstream,
                    semaphore=semaphore,
                    service=MEDMO_MODEL,
                    request_id=request.state.request_id,
                    stream_started=stream_started,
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

    return app


app = create_app()
