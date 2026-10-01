"""Safe, low-cardinality observability primitives.

Callers may report operational stages and opaque correlation identifiers, but
never prompt text, request bodies, URLs, headers, cookies, or error messages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import asyncio
import json
import logging
import re
import sys
import time
from typing import Any, Literal
from uuid import uuid4

logger = logging.getLogger("rag.metrics")


_HANDLER_MARKER = "rag_safe_utc_console"
_REDACTED = "[redacted]"
_EVENTS = frozenset({"ingestion_stage", "ingestion_completed", "ingestion_failed", "medmo_gateway", "medmo_generation", "qdrant_search", "reranker", "stage_begin", "stage_end", "stage_failure"})
_STAGES = frozenset({"accepted", "analytics_bind", "analytics_finish", "analytics_reconcile", "analytics_start", "callback", "claimed", "delivery", "dispatch", "embedding", "generation", "indexing", "memory_write", "metadata_event", "metadata_feedback", "pending", "preparing", "queued", "response_headers", "retry", "stream", "unknown"})
_OUTCOMES = frozenset({"success", "failure", "cancelled"})
_STATUSES = frozenset({"accepted", "answered", "cancelled", "claimed", "delivered", "failed", "generating", "pending", "ready", "uncertain"})
_SAFE_OPAQUE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_TRACE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_UTC_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_SAFE_FIELDS = frozenset({"attempts", "cached_tokens", "completion_tokens", "count", "duration_ms", "elapsed_from_subscription_ms", "error_code", "error_type", "failure_kind", "has_image", "http_status", "input_candidates", "job_id", "kind", "latency_ms", "model", "outcome", "prompt_tokens", "provider", "queue_delay_ms", "reply_message_id", "retrieved_candidates", "retrieved_exam", "retrieved_material", "retrieved_private", "run_id", "selected", "source_collection", "source_group", "source_id", "source_revision", "stage", "status", "subject_type", "timestamp_utc", "trace_id"})
_INTEGER_FIELDS = frozenset({"attempts", "cached_tokens", "completion_tokens", "count", "duration_ms", "elapsed_from_subscription_ms", "http_status", "input_candidates", "latency_ms", "prompt_tokens", "queue_delay_ms", "retrieved_candidates", "retrieved_exam", "retrieved_material", "retrieved_private", "selected", "source_revision"})
_OPAQUE_ID_FIELDS = frozenset({"error_code", "job_id", "reply_message_id", "run_id", "source_id"})
_FINITE_VALUES = {
    "failure_kind": frozenset({"cancelled", "gateway_admission", "incomplete_provider_output", "invalid_provider_response", "source_denied", "timeout", "transport", "unknown"}),
    "kind": frozenset({"answer", "summary", "title", "unknown"}),
    "model": frozenset({"medmo", "medmo-8b", "medmo-8b-fp8", "unknown"}),
    "provider": frozenset({"frappe", "gateway", "medmo", "qdrant", "redis", "unknown"}),
    "source_collection": frozenset({"academic_resources", "private_uploads", "unknown"}),
    "source_group": frozenset({"academic_resources", "private_uploads", "unknown"}),
    "subject_type": frozenset({"academic_resource", "private_file", "unknown"}),
}
_EXCEPTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def configure_safe_namespace_logging(*names: str, stream: Any | None = None) -> None:
    """Enable INFO for selected application namespaces with UTC console output.

    This deliberately configures only callers named by the application.  It
    neither changes root logging nor enables noisy HTTP client namespaces that
    can expose request URLs, headers, or diagnostic bodies.
    """

    destination = stream if stream is not None else sys.stderr
    for name in names:
        target = logging.getLogger(name)
        target.setLevel(logging.INFO)
        target.propagate = False
        handler = next(
            (candidate for candidate in target.handlers if getattr(candidate, _HANDLER_MARKER, False)),
            None,
        )
        if handler is None:
            handler = logging.StreamHandler(destination)
            setattr(handler, _HANDLER_MARKER, True)
            formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s %(message)s")
            formatter.converter = time.gmtime
            handler.setFormatter(formatter)
            target.addHandler(handler)
        handler.setLevel(logging.INFO)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_trace_id(trace_id: str | None) -> str:
    if isinstance(trace_id, str) and _SAFE_TRACE.fullmatch(trace_id):
        return trace_id
    return uuid4().hex


def _safe_scalar(key: str, value: Any) -> int | str | None:
    """Return constrained metadata, never an arbitrary input representation."""
    if key in _INTEGER_FIELDS:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    if key == "outcome":
        return value if isinstance(value, str) and value in _OUTCOMES else None
    if key == "stage":
        return value if isinstance(value, str) and value in _STAGES else None
    if key == "status":
        return value if isinstance(value, str) and value in _STATUSES else None
    if key == "timestamp_utc":
        return value if isinstance(value, str) and _UTC_TIMESTAMP.fullmatch(value) else None
    if key == "trace_id":
        return value if isinstance(value, str) and _SAFE_TRACE.fullmatch(value) else None
    if key == "error_type":
        return value if isinstance(value, str) and _EXCEPTION_NAME.fullmatch(value) else _REDACTED
    if key in _FINITE_VALUES:
        return value if isinstance(value, str) and value in _FINITE_VALUES[key] else _REDACTED
    if key in _OPAQUE_ID_FIELDS:
        return value if isinstance(value, str) and _SAFE_OPAQUE_ID.fullmatch(value) else _REDACTED
    if key == "has_image":
        return "true" if value is True else "false" if value is False else None
    return _REDACTED


def _safe_payload(event: str, fields: dict[str, Any]) -> dict[str, int | str]:
    payload: dict[str, int | str] = {"event": event if event in _EVENTS else "unknown"}
    for key, value in fields.items():
        if key not in _SAFE_FIELDS:
            continue
        safe = _safe_scalar(key, value)
        if safe is not None:
            payload[key] = safe
    return payload


def log_metric(event: str, **fields: Any) -> bool:
    """Emit allowlisted scalar metadata and never raise on handler failure."""
    try:
        # The metrics namespace owns its single UTC handler, so workers and
        # web processes do not depend on a root logger configuration.
        configure_safe_namespace_logging(logger.name)
        logger.info("rag_metric %s", json.dumps(_safe_payload(event, fields), sort_keys=True, separators=(",", ":")))
    except Exception:
        # Telemetry must not make a request, worker, or callback fail.
        return False
    return True


@dataclass(slots=True)
class SafeStageTimer:
    """Emit a begin and a single terminal record with monotonic duration."""

    stage: str
    trace_id: str
    _started_ns: int = field(repr=False)
    _finished: bool = field(default=False, init=False, repr=False)

    @classmethod
    def begin(cls, stage: str, /, *, trace_id: str | None = None, **fields: Any) -> "SafeStageTimer":
        safe_stage = stage if isinstance(stage, str) and stage in _STAGES else "unknown"
        timer = cls(stage=safe_stage, trace_id=_new_trace_id(trace_id), _started_ns=time.monotonic_ns())
        payload = dict(fields)
        for reserved in ("stage", "trace_id", "outcome", "duration_ms", "timestamp_utc"):
            payload.pop(reserved, None)
        log_metric("stage_begin", stage=safe_stage, trace_id=timer.trace_id, timestamp_utc=_utc_timestamp(), **payload)
        return timer

    def end(self, *, outcome: Literal["success", "failure", "cancelled"] = "success", **fields: Any) -> bool:
        """Emit the first terminal state; repeated terminal calls are ignored."""
        if self._finished:
            return False
        self._finished = True
        duration_ms = max(0, (time.monotonic_ns() - self._started_ns) // 1_000_000)
        payload = dict(fields)
        for reserved in ("stage", "trace_id", "outcome", "duration_ms", "timestamp_utc"):
            payload.pop(reserved, None)
        return log_metric(
            "stage_end" if outcome != "failure" else "stage_failure",
            stage=self.stage,
            trace_id=self.trace_id,
            outcome=outcome,
            duration_ms=duration_ms,
            timestamp_utc=_utc_timestamp(),
            **payload,
        )

    def fail(self, error: BaseException | None = None, **fields: Any) -> bool:
        """Log exception class only; error messages and locals never cross the boundary."""
        fields.pop("outcome", None)
        if error is not None:
            fields["error_type"] = error.__class__.__name__
        return self.end(outcome="failure", **fields)

    def __enter__(self) -> "SafeStageTimer":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, _traceback: Any) -> bool:
        if exc is None:
            self.end()
        elif isinstance(exc, asyncio.CancelledError):
            self.end(outcome="cancelled")
        else:
            self.fail(exc)
        return False
