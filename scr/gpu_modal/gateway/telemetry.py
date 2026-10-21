"""Bounded Prometheus series for pools, priority, breakers and token metering.

Every label here comes from a closed vocabulary:

* ``pool`` -- a ``+``-joined subset of the four route names (at most fifteen
  values), never a URL;
* ``priority`` -- ``interactive`` | ``batch``;
* ``route`` -- ``chat`` | ``embedding`` | ``hybrid`` | ``rerank``;
* ``reason`` -- ``REFUSAL_REASONS`` below, or a fallback reason the gateway
  writes as a literal (``circuit_open`` | ``upstream_unreachable`` |
  ``retry_deadline`` | ``not_ready``);
* ``state`` -- a key of ``CIRCUIT_STATE_VALUE`` below;
* ``limit`` -- ``capacity`` | ``interactive_reserve`` | ``batch_ceiling``;
* ``kind`` -- ``prompt`` | ``completion``;
* ``policy`` -- a member of ``ENABLED_FALLBACK_POLICIES`` (gateway config);
* ``tenant`` -- the authenticated *service* key ID (the signed service identity
  or the hash-derived ID of a gateway API key), capped at
  ``TENANT_LABEL_LIMIT`` distinct values per process, with ``other`` beyond it.

The gateway never sees an individual student: callers are services.  No
label, and nothing this module stores, carries a student identifier, query
text, prompt, completion text, path or URL.  The stream meter parses SSE
events only to find content-bearing deltas (for timing) and the integer
``usage`` counts; it keeps neither the text nor the event.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from prometheus_client import Counter, Gauge, Histogram

REFUSAL_REASONS = (
    "rate_limit", "gateway_capacity", "pool_capacity", "route_capacity",
    "queue_full", "queue_timeout", "circuit_open", "generation_disabled",
)
CIRCUIT_STATE_VALUE = {"closed": 0, "half_open": 1, "open": 2}
NO_POOL = "none"
TENANT_LABEL_LIMIT = 16
TENANT_OVERFLOW = "other"
TENANT_INVALID = "invalid"

POOL_INFLIGHT = Gauge(
    "gateway_pool_inflight", "Requests admitted to an upstream pool, by priority class", ("pool", "priority"),
)
POOL_QUEUE_DEPTH = Gauge(
    "gateway_pool_queue_depth", "Interactive requests waiting (bounded) for a pool slot", ("pool",),
)
POOL_CAPACITY = Gauge(
    "gateway_pool_capacity", "Per-replica admission limits of an upstream pool", ("pool", "limit"),
)
ADMISSION_REFUSALS = Counter(
    "gateway_admission_refusals_total",
    "Gateway-owned refusals before dispatch, by pool, priority class and reason",
    ("pool", "priority", "reason"),
)
CIRCUIT_STATE = Gauge(
    "gateway_circuit_state", "Upstream pool circuit: 0 closed, 1 half-open, 2 open", ("pool",),
)
CIRCUIT_TRANSITIONS = Counter(
    "gateway_circuit_transitions_total", "Upstream pool circuit transitions, by new state", ("pool", "state"),
)
FALLBACKS = Counter(
    "gateway_fallbacks_total", "Fallback policy applications", ("pool", "policy", "reason"),
)
UPSTREAM_READY = Gauge(
    "gateway_upstream_ready", "Last /readyz verdict for an upstream pool: 1 ready, 0 not ready", ("pool",),
)
TOKENS = Counter(
    "gateway_tokens_total", "Upstream-reported token usage, by service tenant", ("tenant", "route", "kind"),
)
UNMETERED = Counter(
    "gateway_unmetered_responses_total", "Successful upstream responses that carried no usage counts", ("route",),
)
TTFT = Histogram(
    "gateway_time_to_first_token_seconds",
    "Gateway receipt of a streamed chat request to its first content-bearing SSE event",
    ("pool", "priority"),
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, 34, 60, 120, 300, 600),
)
INTER_TOKEN = Histogram(
    "gateway_inter_token_seconds",
    "Gap between consecutive content-bearing SSE events as observed at the gateway",
    ("pool",),
    buckets=(0.005, 0.01, 0.02, 0.035, 0.05, 0.075, 0.1, 0.15, 0.25, 0.5, 1, 2, 5),
)

# Cost evidence is process-local and label-free. A probe may find an already
# warm container: these counters must never be presented as actual GPU wakes.
WAKE_CYCLES = Counter("gateway_generation_wake_cycles_total", "Uncached singleflight generation preflight cycles, not container starts")
EXPLICIT_PROBES = Counter("gateway_explicit_readiness_probes_total", "Upstream health GETs issued by readiness, not container starts")
WAKE_FAILURES = Counter("gateway_generation_wake_failures_total", "Preflight cycles ending without readiness")
READINESS_SECONDS = Histogram(
    "gateway_generation_time_to_ready_seconds", "Uncached leader preflight to ready, including capacity wait; warm and cold",
    buckets=(.1, 1, 5, 15, 30, 60, 120, 180, 300, 600, 900, 1200),
)
COLD_READY_SECONDS = Histogram(
    "gateway_generation_cold_time_to_ready_seconds", "Leader preflight to ready after an observed upstream 503; not proof of a container start",
    buckets=(1, 5, 15, 30, 60, 120, 180, 300, 600, 900, 1200),
)
SEALED_ANSWERS = Counter("gateway_sealed_answers_total", "Successfully sealed generation responses; delivery/view not implied")


_TENANT_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


class TenantLabels:
    """Map authenticated service key IDs onto a bounded label set."""

    def __init__(self, limit: int = TENANT_LABEL_LIMIT) -> None:
        self._limit = limit
        self._known: set[str] = set()

    def label(self, key_id: object) -> str:
        if not isinstance(key_id, str) or _TENANT_PATTERN.fullmatch(key_id) is None:
            return TENANT_INVALID
        if key_id in self._known:
            return key_id
        if len(self._known) >= self._limit:
            return TENANT_OVERFLOW
        self._known.add(key_id)
        return key_id


def usage_counts(usage: object) -> tuple[int, int] | None:
    """Return ``(prompt, completion)`` from an OpenAI ``usage`` object, or ``None``."""

    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens", 0)
    if isinstance(prompt, bool) or not isinstance(prompt, int) or prompt < 0:
        return None
    if isinstance(completion, bool) or not isinstance(completion, int) or completion < 0:
        return None
    return prompt, completion


def record_usage(*, tenant: str, route: str, usage: tuple[int, int] | None) -> None:
    if usage is None:
        UNMETERED.labels(route).inc()
        return
    prompt, completion = usage
    TOKENS.labels(tenant, route, "prompt").inc(prompt)
    TOKENS.labels(tenant, route, "completion").inc(completion)


#: A JSON body larger than this is not parsed for ``usage``; it is counted as
#: unmetered instead.  Embedding responses carry vectors and can be large.
MAX_METERED_JSON_BYTES = 4 * 1024 * 1024


def usage_from_json_body(content: bytes, content_type: str | None) -> tuple[int, int] | None:
    if not content or len(content) > MAX_METERED_JSON_BYTES:
        return None
    if content_type is not None and "json" not in content_type.lower():
        return None
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return None
    return usage_counts(parsed.get("usage")) if isinstance(parsed, dict) else None


def _has_content(event: dict[str, Any]) -> bool:
    choices = event.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            for key in ("content", "reasoning_content"):
                value = delta.get(key)
                if isinstance(value, str) and value:
                    return True
        text = choice.get("text")
        if isinstance(text, str) and text:
            return True
    return False


class StreamMeter:
    """Observe TTFT, inter-token gaps and final ``usage`` on a relayed SSE stream.

    Uses ``time.monotonic`` so it is independent of the transport timings the
    relay already records with ``perf_counter``.  Bounded: an event larger than
    ``MAX_EVENT_BYTES`` disables metering for the rest of that stream rather
    than buffering it.
    """

    MAX_EVENT_BYTES = 256 * 1024

    def __init__(
        self,
        *,
        origin: float,
        pool: str,
        priority: str,
        tenant: str,
        route: str,
        on_transport_failure: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._origin = origin
        self._pool = pool
        self._priority = priority
        self._tenant = tenant
        self._route = route
        self._on_transport_failure = on_transport_failure
        self._clock = clock
        self._buffer = bytearray()
        self._disabled = False
        self._last_token_at: float | None = None
        self.content_events = 0
        self.usage: tuple[int, int] | None = None

    def feed(self, chunk: bytes) -> None:
        if self._disabled or not chunk:
            return
        self._buffer += chunk
        if b"\r" in self._buffer:
            self._buffer = bytearray(self._buffer.replace(b"\r\n", b"\n"))
        now = self._clock()
        while True:
            boundary = self._buffer.find(b"\n\n")
            if boundary < 0:
                break
            event = bytes(self._buffer[:boundary])
            del self._buffer[: boundary + 2]
            self._event(event, now)
        if len(self._buffer) > self.MAX_EVENT_BYTES:
            self._disabled = True
            self._buffer.clear()

    def _event(self, event: bytes, now: float) -> None:
        for line in event.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            counts = usage_counts(parsed.get("usage"))
            if counts is not None:
                self.usage = counts
            if _has_content(parsed):
                if self._last_token_at is None:
                    TTFT.labels(self._pool, self._priority).observe(max(0.0, now - self._origin))
                else:
                    INTER_TOKEN.labels(self._pool).observe(max(0.0, now - self._last_token_at))
                self._last_token_at = now
                self.content_events += 1

    def finish(self, transport_result: str) -> None:
        """Record usage once; report a transport failure to the pool's breaker."""

        record_usage(tenant=self._tenant, route=self._route, usage=self.usage)
        if transport_result in {"stream_error", "close_error"} and self._on_transport_failure is not None:
            self._on_transport_failure()
